# PLLM LangGraph Improvements

This folder contains an improved version of the baseline PLLM approach using LangGraph for modular, stateful workflows.

## Key Improvements
- **Modular Workflow**: Broken into nodes (evaluate, resolve, build, run, handle_error, log).
- **State Management**: Persistent state across iterations with error tracking.
- **Conditional Logic**: Dynamic error handling and retry loops.
- **Observability**: Built-in logging and state transitions.

## Setup
1. Install dependencies: `pip install -r requirements_langgraph.txt`
2. Ensure Ollama is running and accessible.
3. Run the script: `python pllm_langgraph.py -f /path/to/snippet.py -m llama3.1:8b`

## Usage
- Arguments similar to baseline: `-f` (file), `-b` (base URL), `-m` (model), `-l` (max loops), `-ra` (RAG flag).
- The graph will execute the workflow, handling errors iteratively.

## Files
- `pllm_langgraph.py`: Main LangGraph implementation.
- `requirements_langgraph.txt`: Dependencies for LangGraph.
- Reuses helpers from `helpers/` folder.