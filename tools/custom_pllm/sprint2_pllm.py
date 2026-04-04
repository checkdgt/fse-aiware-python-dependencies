import os
import argparse
from typing import TypedDict, List, Dict, Any
from langgraph.graph import StateGraph, END
from helpers.ollama_helper_tester import OllamaHelper
from helpers.py_pi_query import PyPIQuery
from helpers.build_dockerfile import DockerHelper
from helpers.deps_scraper import DepsScraper
import time


# --------- STATE SCHEMA ---------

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
    failure_memory: List[Dict[str, Any]]
    last_error_count: int



# --------- GLOBALS + CACHE ---------

ollama_helper = None
pypi = None
deps = None
docker_helper = None
pypi_cache = {}

# -------- HELPERS ---------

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


def cached_get_module_specifics(input_data):
    key = str(input_data)
    if key in pypi_cache:
        return pypi_cache[key]

    result = pypi.get_module_specifics(input_data)
    pypi_cache[key] = result
    return result


def is_repeated_failure(state: PLLMState):
    current_key = (
        tuple(sorted(state["python_modules"].items())),
        state.get("python_version"),
    )
    for past in state["failure_memory"]:
        past_key = (
            tuple(sorted(past.get("modules", {}).items())),
            past.get("python_version"),
        )
        if past_key == current_key:
            return True
    return False


def get_tried_versions_for_module(state: PLLMState, module_name: str):
    tried = set()
    for past in state.get("failure_memory", []):
        version = past.get("modules", {}).get(module_name)
        if version:
            tried.add(version)
    return tried



# --------- NODES ----------

def evaluate_file_node(state: PLLMState) -> PLLMState:
    if not ollama_helper:
        init_helpers(state)

    try:
        state["python_file"] = ollama_helper.read_python_file(state["file_path"])
        llm_eval = ollama_helper.evaluate_file(state["file_path"])

        state["python_version"] = llm_eval.get("python_version", "3.8")

        modules = llm_eval.get("python_modules", {})
        if isinstance(modules, list):
            state["python_modules"] = {mod: "" for mod in modules}
        else:
            state["python_modules"] = modules

        state["logs"].append("Evaluated file")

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

        python_modules_list, state["python_version"] = cached_get_module_specifics({
            "python_modules": list(state["python_modules"].keys()),
            "python_version": state["python_version"]
        })

        state["python_modules"] = ollama_helper.get_module_versions({
            "python_modules": python_modules_list,
            "python_version": state["python_version"]
        })

        for mod, ver in list(state["python_modules"].items()):
            if not ver or (isinstance(ver, str) and ver.lower() == "none") or not is_valid_version(str(ver)):
                state["python_modules"][mod] = ""

        state["logs"].append("Modules resolved")

    except Exception as e:
        state["errors"].append({"type": "ResolutionError", "details": str(e)})

    return state


def validate_dependencies_node(state: PLLMState) -> PLLMState:
    try:
        invalid = [m for m, v in state["python_modules"].items() if not v or not is_valid_version(str(v))]

        if invalid:
            state["errors"].append({
                "type": "ValidationError",
                "details": f"Missing or invalid versions for {invalid}"
            })
            state["build_success"] = False
        else:
            state["logs"].append("Validation passed")

    except Exception as e:
        state["errors"].append({"type": "ValidationError", "details": str(e)})

    return state


def build_container_node(state: PLLMState) -> PLLMState:
    try:
        if is_repeated_failure(state):
            state["logs"].append("Skipping repeated failure config")
            state["build_success"] = False
            return state

        docker_helper.create_dockerfile({
            "python_version": state["python_version"],
            "python_modules": state["python_modules"]
        }, state["file_path"])

        success, _, error, error_type = docker_helper.build_dockerfile(state["file_path"])
        state["build_success"] = success

        if not success:
            state["errors"].append({"type": error_type, "details": error})

    except Exception as e:
        state["errors"].append({"type": "BuildError", "details": str(e)})

    return state


def run_container_node(state: PLLMState) -> PLLMState:
    try:
        output = docker_helper.run_container_test()

        error_type, details = ollama_helper.process_error(
            output,
            state["errors"],
            {
                "python_modules": state["python_modules"],
                "python_version": state["python_version"]
            }
        )

        state["run_success"] = (error_type is None or error_type == "None")

        if not state["run_success"]:
            state["errors"].append({"type": error_type, "details": details})

    except Exception as e:
        state["errors"].append({"type": "RunError", "details": str(e)})

    return state


def is_valid_version(version):
    import re
    return bool(re.match(r'^\d+(?:\.\d+)*(?:[a-zA-Z0-9]+)?$', version))


def extract_available_versions(error_details):
    """Extract available versions from pip error message.
    Example: 'from versions: 2.32.2, 2.32.3, 2.32.4)' returns ['2.32.2', '2.32.3', '2.32.4']"""
    import re
    match = re.search(r'from versions:\s*([^)]+)\)', error_details)
    if match:
        version_str = match.group(1)
        versions = [v.strip() for v in version_str.split(',')]
        # Ignore invalid or placeholder versions like 'none'
        valid_versions = [v for v in versions if v and v.lower() != 'none' and is_valid_version(v)]
        return valid_versions
    return []


def select_latest_version(versions):
    """Select the latest valid version from a list."""
    if not versions:
        return None

    # Filter only truly parseable versions
    filtered_versions = [v for v in versions if is_valid_version(v)]
    if not filtered_versions:
        return None

    try:
        def version_key(v):
            parts = []
            for part in v.split('.'):
                numeric_part = ''
                for char in part:
                    if char.isdigit():
                        numeric_part += char
                    else:
                        break
                parts.append(int(numeric_part) if numeric_part else 0)
            return tuple(parts)
        
        sorted_versions = sorted(filtered_versions, key=version_key, reverse=True)
        return sorted_versions[0]
    except Exception:
        return filtered_versions[-1] if filtered_versions else None


def handle_error_node(state: PLLMState) -> PLLMState:
    # Stop if max iterations reached
    if state["iteration"] >= state["max_iterations"]:
        return state

    # Early stopping (Useful for final evaluation)
    if len(state["errors"]) == state.get("last_error_count", -1):
        state["logs"].append("No progress, stopping early")
        state["iteration"] = state["max_iterations"]
        return state

    state["last_error_count"] = len(state["errors"])

    if not state["errors"]:
        return state

    last_error = state["errors"][-1]
    error_type = last_error.get("type", "Unknown")
    module = last_error.get("module")

    # Detect repeated state
    current_signature = {
        "modules": state["python_modules"].copy(),
        "python_version": state.get("python_version")
    }

    if current_signature in state.get("attempted_fixes", []):
        state["logs"].append("Repeated state detected → resetting versions")
        for mod in state["python_modules"]:
            state["python_modules"][mod] = ""
        state["iteration"] += 1
        state["errors"] = []
        return state

    state.setdefault("attempted_fixes", []).append(current_signature)

    if error_type in ["ImportError", "ModuleNotFound", "AttributeError"]:
        if module and module in state["python_modules"]:
            state["logs"].append(f"Removing problematic module: {module}")
            state["python_modules"].pop(module, None)

    elif error_type in ["VersionNotFound", "DependencyConflict"]:
        state["logs"].append("Resetting all module versions")
        for mod in state["python_modules"]:
            state["python_modules"][mod] = ""

    elif error_type in ["SyntaxError", "NameError"]:
        state["logs"].append("Code-level error detected → stopping")
        state["iteration"] = state["max_iterations"]
        return state

    else:
        state["logs"].append(f"Fallback reset for error: {error_type}")
        for mod in state["python_modules"]:
            state["python_modules"][mod] = ""

    state["iteration"] += 1
    state["errors"] = []

    return state


def log_results_node(state: PLLMState) -> PLLMState:
    total_time = time.time() - state["start_time"]

    print("\n----- FINAL LOGS ------")
    print("\n".join(state["logs"]))
    print(f"\nTime: {total_time:.2f}s | Iterations: {state['iteration']} | Success: {state['run_success']}")

    return state


# ----------- GRAPH ----------
def create_pllm_graph():
    graph = StateGraph(PLLMState)

    graph.add_node("evaluate", evaluate_file_node)
    graph.add_node("resolve", resolve_modules_node)
    graph.add_node("validate", validate_dependencies_node)
    graph.add_node("build", build_container_node)
    graph.add_node("run", run_container_node)
    graph.add_node("handle_error", handle_error_node)
    graph.add_node("log", log_results_node)

    graph.set_entry_point("evaluate")

    graph.add_edge("evaluate", "resolve")
    graph.add_edge("resolve", "validate")

    graph.add_conditional_edges(
        "validate",
        lambda state: "build" if not state["errors"] else "handle_error"
    )

    graph.add_conditional_edges(
        "build",
        lambda state: "run" if state["build_success"] else "handle_error"
    )

    graph.add_conditional_edges(
        "run",
        lambda state: "log"
        if state["run_success"] or state["iteration"] >= state["max_iterations"]
        else "handle_error"
    )

    graph.add_conditional_edges(
        "handle_error",
        lambda state: "log"
        if state["iteration"] >= state["max_iterations"]
        else "resolve"
    )

    graph.add_edge("log", END)

    return graph.compile()



# -------- MAIN ---------

def main():
    parser = argparse.ArgumentParser()

    parser.add_argument('-f', '--file', required=True)
    parser.add_argument('-b', '--base', default='http://localhost:11434')
    parser.add_argument('-m', '--model', default='llama3.1:8b')
    parser.add_argument('-l', '--loop', type=int, default=5)
    parser.add_argument('-ra', '--rag', type=bool, default=True)

    args = parser.parse_args()

    target_dir = os.path.dirname(args.file) or os.getcwd()
    candidate_base_modules = os.path.join(target_dir, "modules")

    def safe_base_modules(path):
        try:
            os.makedirs(path, exist_ok=True)
            return path
        except PermissionError:
            return None

    base_modules = safe_base_modules(candidate_base_modules)
    if base_modules is None:
        candidate_base_modules = os.path.join(os.getcwd(), "modules")
        base_modules = safe_base_modules(candidate_base_modules)

    if base_modules is None:
        candidate_base_modules = os.path.expanduser("~/.custom_pllm/modules")
        base_modules = safe_base_modules(candidate_base_modules)

    if base_modules is None:
        raise PermissionError(f"No writable modules directory found. Tried: {candidate_base_modules}")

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
        "base_modules": base_modules,
        "rag": args.rag,
        "model": args.model,
        "base_url": args.base,

        # NEW
        "failure_memory": [],
        "attempted_fixes": [],
        "last_error_count": -1
    }

    graph = create_pllm_graph()
    graph.invoke(initial_state)


if __name__ == "__main__":
    main()