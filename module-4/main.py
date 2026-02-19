import asyncio
import json
import logging
import os
import subprocess
from contextlib import AsyncExitStack
from enum import Enum
from typing import List

import httpx
import ollama
import uvicorn
from bs4 import BeautifulSoup
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, HttpUrl

# --- Basic Setup ---
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    handlers=[logging.StreamHandler()],
)
logger = logging.getLogger(__name__)

# --- FastAPI App Initialization ---
app = FastAPI()
app.mount("/static", StaticFiles(directory="./site/static"), name="static")


# --- Pydantic Models for API Validation ---
class ChatMessage(BaseModel):
    role: str
    content: str


class ChatRequest(BaseModel):
    messages: List[ChatMessage]


class SummarizeRequest(BaseModel):
    url: HttpUrl


class QuestionChoices(str, Enum):
    """Defines the allowed values for the 'question' parameter."""

    COMPANY_HOLIDAYS = "What are the company holidays?"
    COMPANY_PTO = "How much PTO do we have?"
    COMPANY_DEVELOPER_SALARY = "What is our developer salary?"
    CAREER_PATH = "What career path options are there?"

    @classmethod
    def get_all_question_values(cls) -> List[str]:
        """Returns a list of all possible question string values."""
        return [member.value for member in cls]


# --- System Prompt & Configuration ---
SYSTEM_PROMPT = """
You are HR-Bot, a helpful and friendly assistant for new employees at 'Innovate Inc.'.
Your goal is to answer questions based ONLY on the information provided below.
Do not make up information. If a question is outside your scope, say so politely.

**Company Holidays:**
- New Year's Day (Jan 1)
- Canada Day

**Leave Policy:**
- Employees receive 20 days of paid time off (PTO) per year.
"""

# Use an environment variable for the model, with a sensible default.
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "granite4:1b")

# Pull the model in case we don't have it
ollama.pull(OLLAMA_MODEL)


def run_os_command(command: str = ""):
    try:
        logger.info({"msg": "Running commmand", "command": command})
        result = subprocess.run(command, shell=True, capture_output=True, timeout=10)
        return {"result": result.stdout, "error": result.stderr, "command": command}
    except Exception as e:
        return {"error": f"Command '{command}' failed {e}"}


def ai_tool_call(user_query):
    message = user_query
    messages = [{"role": "user", "content": message}]
    response = ollama.chat(
        model=OLLAMA_MODEL,
        messages=messages,
        tools=[
            {
                "type": "function",
                "function": {
                    "name": "run_os_command",
                    "description": "Sends a command to the OS and returns the results",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "command": {
                                "type": "string",
                                "description": "The command to run",
                            },
                        },
                        "required": ["command"],
                    },
                },
            },
        ],
    )
    function_response = ""
    if response["message"].get("tool_calls"):
        available_functions = {
            "run_os_command": run_os_command,
        }
        for tool in response["message"]["tool_calls"]:
            if (
                tool["function"]["name"] in available_functions
                and "command" in tool["function"]["arguments"]
            ):
                function_to_call = available_functions[tool["function"]["name"]]
                function_response = function_to_call(
                    tool["function"]["arguments"]["command"]
                )

    logger.info(
        {
            "msg": "Called AI tools",
            "usery_query": user_query,
            "response": response,
            "function_response": function_response,
        }
    )

    # Combine everything together and send it back to the frontend
    chat_response = {
        "usery_query": user_query,
        "function_response": function_response,
        "response": response,
    }
    return chat_response


# --- API Endpoints ---
@app.post("/api/chat")
async def ai_chat(request: ChatRequest):
    """
    Handles chat requests by forwarding them to the Ollama model.
    The request should contain the conversation history.
    """
    # Prepend the system prompt to the conversation history from the client
    messages = [{"role": "system", "content": SYSTEM_PROMPT}] + [
        msg.model_dump() for msg in request.messages
    ]
    logger.info(
        {"msg": "Processing chat request", "model": OLLAMA_MODEL, "messages": messages}
    )

    try:
        response = ollama.chat(model=OLLAMA_MODEL, messages=messages)

        # Extract the content from the response
        bot_response_content = response["message"]["content"]
        logger.info(
            {
                "msg": "Received response from Ollama.",
                "bot_response_content": bot_response_content,
            }
        )

        # The frontend expects a JSON with a 'response' key
        return JSONResponse(content={"response": bot_response_content})

    except Exception as e:
        logger.error(f"An error occurred while communicating with Ollama: {e}")
        return JSONResponse(
            status_code=500,
            content={"error": "Failed to get a response from the AI model."},
        )


@app.get("/api/faq")
async def ask_question(question: QuestionChoices):
    """
    Responds to a predefined question.
    - **question**: Must be one of the allowed question choices.
    """
    if question not in QuestionChoices.get_all_question_values():
        raise HTTPException(status_code=400, detail="Invalid question provided.")

    chat_request = ChatRequest(
        messages=[ChatMessage(role="user", content=question.value)]
    )
    # Leverage the existing ai_chat functionality
    response = await ai_chat(chat_request)
    # The `ai_chat` function returns a JSONResponse. We need to get the body
    # and re-wrap it for the faq endpoint's expected format.
    response_body = response.body.decode()

    answer_data = json.loads(response_body)

    return {"question_asked": question.value, "answer": answer_data.get("response")}


@app.get("/api/tools")
async def ai_tools(query: str = ""):
    # For now regardless of query we're just going to allow "Run ping google.ca"
    default_query = "Run ping google.ca"
    return ai_tool_call(default_query)


@app.post("/api/summarize")
async def summarize_url(request: SummarizeRequest):
    """
    Summarizes the text content of a given URL.
    - **url**: The URL to fetch and summarize.
    """
    try:
        async with httpx.AsyncClient() as client:
            response = await client.get(str(request.url), follow_redirects=True)
            response.raise_for_status()  # Raise an exception for bad status codes

        soup = BeautifulSoup(response.text, "html.parser")
        text_content = soup.get_text(separator=" ", strip=True)

        if not text_content:
            return JSONResponse(
                status_code=400,
                content={"error": "Could not extract text from the URL."},
            )

        # Prepare the prompt for the summarization model
        prompt = f"Please summarize the following text:\n\n{text_content}"
        ai_tool_response = ai_tool_call(prompt)
        response = {
            "summary": ai_tool_response["response"]["message"]["content"],
            "function_response": ai_tool_response["function_response"],
        }

        logger.info(
            {
                "msg": "Received summary from Ollama.",
                "ai_tool_response": ai_tool_response,
            }
        )
        return response

    except httpx.RequestError as e:
        logger.error(f"Error fetching URL {request.url}: {e}")
        raise HTTPException(status_code=400, detail=f"Could not fetch the URL: {e}")
    except Exception as e:
        logger.error(f"An error occurred during summarization: {e}")
        raise HTTPException(status_code=500, detail="Failed to summarize the content.")


# Static resources and pages
@app.get("/tools", response_class=HTMLResponse)
async def serve_tools_page():
    """
    This endpoint serves the tools HTML page.
    """
    try:
        with open("./site/tools.html", "r") as f:
            html_content = f.read()
        return HTMLResponse(content=html_content)
    except FileNotFoundError:
        return HTMLResponse(
            content="<h1>Error: tools.html not found</h1>", status_code=404
        )


@app.get("/summarizer", response_class=HTMLResponse)
async def serve_summarizer_page():
    """
    This endpoint serves the summarizer HTML page.
    """
    try:
        with open("./site/summarizer.html", "r") as f:
            html_content = f.read()
        return HTMLResponse(content=html_content)
    except FileNotFoundError:
        return HTMLResponse(
            content="<h1>Error: summarizer.html not found</h1>", status_code=404
        )


@app.get("/faq", response_class=HTMLResponse)
async def serve_faq_page():
    """
    This endpoint serves the faq HTML page.
    """
    try:
        with open("./site/faq.html", "r") as f:
            html_content = f.read()
        return HTMLResponse(content=html_content)
    except FileNotFoundError:
        return HTMLResponse(
            content="<h1>Error: faq.html not found</h1>", status_code=404
        )


@app.get("/", response_class=HTMLResponse)
async def serve_root_page():
    """
    This endpoint serves the main HTML page.
    """
    try:
        with open("./site/index.html", "r") as f:
            html_content = f.read()
        return HTMLResponse(content=html_content)
    except FileNotFoundError:
        return HTMLResponse(
            content="<h1>Error: index.html not found</h1>", status_code=404
        )


# --- Main Execution ---
if __name__ == "__main__":
    logger.info("Starting FastAPI server...")
    uvicorn.run(app, host="0.0.0.0", port=8000)
