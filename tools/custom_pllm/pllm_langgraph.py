import argparse
from typing import TypedDict, List, Dict, Any
from langgraph.graph import StateGraph, END
from helpers.ollama_helper_tester import OllamaHelper
from helpers.py_pi_query import PyPIQuery
from helpers.build_dockerfile import DockerHelper
from helpers.deps_scraper import DepsScraper
import time

# State Schema
# --------------------------
class PLLMState(TypedDict):
    file_path: str
    python_file: str
    python_version: str
    python_modules: Dict[str, str]
    iteration: int
    max_iterations: int
    errors: List[Dict[str, Any]]
    build_success: bool
    run_success: bool
    logs: List[str]
    start_time: float
    base_modules: str
    rag: bool
    model: str
    base_url: str


# Global Helpers
# -------------------------
ollama_helper = None
pypi = None
deps = None
docker_helper = None

def init_helpers(state: PLLMState):
    global ollama_helper, pypi, deps, docker_helper

    ollama_helper = OllamaHelper(
        base_url=state["base_url"],
        model=state["model"],
        logging=True,
        temp=0.7,
        base_modules=state["base_modules"],
        rag=state["rag"]
    )
    pypi = PyPIQuery(logging=True, base_modules=state["base_modules"])
    deps = DepsScraper(logging=True)
    docker_helper = DockerHelper(logging=True)

# Nodes
# --------------------------
def evaluate_file_node(state: PLLMState) -> PLLMState:
    if not ollama_helper:
        init_helpers(state)

    try:
        raw_file = ollama_helper.read_python_file(state["file_path"])
        state["python_file"] = raw_file

        llm_eval = ollama_helper.evaluate_file(state["file_path"])
        state["python_version"] = llm_eval.get("python_version", "3.8")
        
        # LLM may return python_modules as a list, convert to dict
        modules = llm_eval.get("python_modules", {})
        if isinstance(modules, list):
            state["python_modules"] = {mod: "" for mod in modules}
        else:
            state["python_modules"] = modules

        state["logs"].append(f"Evaluated file: {state['file_path']}")

    except Exception as e:
        state["errors"].append({"type": "EvaluationError", "details": str(e)})
        state["logs"].append(f"Evaluation failed: {e}")

    return state


def resolve_modules_node(state: PLLMState) -> PLLMState:
    try:
        python_deps = []

        if state["rag"]:
            python_deps = deps.find_word_in_file(state["file_path"], 'import', [])

        python_deps = pypi.check_module_name(
            python_deps + list(state["python_modules"].keys())
        )

        state["python_modules"] = {mod: "" for mod in python_deps}

        python_modules_list, state["python_version"] = pypi.get_module_specifics({
            "python_modules": list(state["python_modules"].keys()),
            "python_version": state["python_version"]
        })

        module_versions = ollama_helper.get_module_versions({
            "python_modules": python_modules_list,
            "python_version": state["python_version"]
        })

        state["python_modules"] = module_versions

        state["logs"].append("Modules resolved successfully")

    except Exception as e:
        state["errors"].append({"type": "ResolutionError", "details": str(e)})
        state["logs"].append(f"Module resolution failed: {e}")

    return state


def build_container_node(state: PLLMState) -> PLLMState:
    try:
        docker_helper.create_dockerfile({
            "python_version": state["python_version"],
            "python_modules": state["python_modules"]
        }, state["file_path"])

        success, output, error, error_type = docker_helper.build_dockerfile(state["file_path"])

        state["build_success"] = success

        if not success:
            state["errors"].append({"type": error_type, "details": error})
            state["logs"].append(f"Build failed: {error_type}")
        else:
            state["logs"].append("Container built successfully")

    except Exception as e:
        state["errors"].append({"type": "BuildError", "details": str(e)})
        state["logs"].append(f"Build exception: {e}")

    return state


def run_container_node(state: PLLMState) -> PLLMState:
    try:
        output = docker_helper.run_container_test()

        print("\n----- RUN OUTPUT -----")
        print(output)

        error_type, details = ollama_helper.process_error(
            output,
            state["errors"],
            {
                "python_modules": state["python_modules"],
                "python_version": state["python_version"]
            }
        )

        print("Detected error_type:", error_type)

        state["run_success"] = (error_type is None or error_type == "None")

        if not state["run_success"]:
            state["errors"].append({"type": error_type, "details": details})
            state["logs"].append(f"Run failed: {error_type}")
        else:
            state["logs"].append("Container run successful")

    except Exception as e:
        state["errors"].append({"type": "RunError", "details": str(e)})
        state["logs"].append(f"Run exception: {e}")

    return state


def handle_error_node(state: PLLMState) -> PLLMState:
    if state["iteration"] >= state["max_iterations"]:
        state["logs"].append("Max iterations reached. Stopping.")
        return state

    if state["errors"]:
        last_error = state["errors"][-1]
        error_type = last_error["type"]

        if error_type == "ImportError":
            new_module = ollama_helper.update_llm_eval(
                last_error.get("module"),
                {"python_modules": state["python_modules"]}
            )

            if new_module:
                state["python_modules"].update(new_module)

        elif error_type == "VersionNotFound":
            pass

        state["iteration"] += 1
        state["logs"].append(f"Handled error: {error_type}, iteration {state['iteration']}")

    return state


def log_results_node(state: PLLMState) -> PLLMState:
    total_time = time.time() - state["start_time"]

    state["logs"].append(
        f"Total time: {total_time:.2f}s, Iterations: {state['iteration']}, Success: {state['run_success']}"
    )

    print("\n----- FINAL LOGS ------")
    print("\n".join(state["logs"]))

    return state


# Graph Construction
# ---------------------------

def create_pllm_graph():
    graph = StateGraph(PLLMState)

    graph.add_node("evaluate", evaluate_file_node)
    graph.add_node("resolve", resolve_modules_node)
    graph.add_node("build", build_container_node)
    graph.add_node("run", run_container_node)
    graph.add_node("handle_error", handle_error_node)
    graph.add_node("log", log_results_node)

    graph.add_edge("evaluate", "resolve")
    graph.add_edge("resolve", "build")

    graph.add_conditional_edges(
        "build",
        lambda state: "run" if state["build_success"] else "handle_error",
    )

    graph.add_conditional_edges(
        "run",
        lambda state: "log"
        if state["run_success"] or state["iteration"] >= state["max_iterations"]
        else "handle_error",
    )

    graph.add_conditional_edges(
        "handle_error",
        lambda state: "log"
        if state["iteration"] >= state["max_iterations"]
        else "build",
    )

    graph.add_edge("log", END)

    graph.set_entry_point("evaluate")

    return graph.compile()


# Main
# -----------------------------

def main():
    parser = argparse.ArgumentParser(description='PLLM LangGraph Executor')

    parser.add_argument('-f', '--file', type=str, required=True)
    parser.add_argument('-b', '--base', type=str, default='http://localhost:11434')
    parser.add_argument('-m', '--model', type=str, default='llama3.1:8b')
    parser.add_argument('-l', '--loop', type=int, default=5)
    parser.add_argument('-ra', '--rag', type=bool, default=True)

    args = parser.parse_args()

    initial_state: PLLMState = {
        "file_path": args.file,
        "python_file": "",
        "python_version": "3.8",
        "python_modules": {},
        "iteration": 0,
        "max_iterations": args.loop,
        "errors": [],
        "build_success": False,
        "run_success": False,
        "logs": [],
        "start_time": time.time(),
        "base_modules": "/".join(args.file.split('/')[:-1]) + "/modules",
        "rag": args.rag,
        "model": args.model,
        "base_url": args.base,
    }

    graph = create_pllm_graph()
    graph.invoke(initial_state)

    print("\nPLLM LangGraph execution complete.")


if __name__ == "__main__":
    main()