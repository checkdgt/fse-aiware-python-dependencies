# langgraph_pipeline_full.py
import os
import argparse
import time
import re
from typing import TypedDict, List, Dict, Any
from langgraph.graph import StateGraph, END
from helpers.ollama_helper_tester import OllamaHelper
from helpers.py_pi_query import PyPIQuery
from helpers.build_dockerfile import DockerHelper
from helpers.deps_scraper import DepsScraper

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
    attempted_fixes: List[Dict[str, Any]]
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
        state.get("python_version")
    )
    for past in state["failure_memory"]:
        past_key = (
            tuple(sorted(past.get("modules", {}).items())),
            past.get("python_version")
        )
        if past_key == current_key:
            return True
    return False

def is_valid_version(version):
    return bool(re.match(r'^\d+(?:\.\d+)*(?:[a-zA-Z0-9]+)?$', version))

def extract_available_versions(error_details):
    match = re.search(r'from versions:\s*([^)]+)\)', error_details)
    if match:
        versions = [v.strip() for v in match.group(1).split(',')]
        return [v for v in versions if v.lower() != 'none' and is_valid_version(v)]
    return []

def select_latest_version(versions):
    if not versions:
        return None
    def version_key(v):
        parts = []
        for part in v.split('.'):
            num = ''.join(filter(str.isdigit, part))
            parts.append(int(num) if num else 0)
        return tuple(parts)
    return sorted(versions, key=version_key, reverse=True)[0]

# --------- NODES ----------
def evaluate_file_node(state: PLLMState) -> PLLMState:
    if not ollama_helper:
        init_helpers(state)
    try:
        state["python_file"] = ollama_helper.read_python_file(state["file_path"])
        llm_eval = ollama_helper.evaluate_file(state["file_path"])
        
        # Validate that we got proper module data
        if not llm_eval or not isinstance(llm_eval, dict) or "python_modules" not in llm_eval:
            state["errors"].append({"type": "EvaluationError", "details": "LLM returned invalid evaluation data"})
            state["logs"].append("Evaluation returned invalid data")
            return state
        
        state["python_version"] = llm_eval.get("python_version", "3.8")
        modules = llm_eval.get("python_modules", [])
        
        # Ensure modules is a list or dict with actual content
        if isinstance(modules, list):
            if not modules:
                state["errors"].append({"type": "EvaluationError", "details": "No modules found in file"})
                state["logs"].append("No modules detected in evaluation")
                return state
            state["python_modules"] = {mod: "" for mod in modules}
        elif isinstance(modules, dict):
            if not modules:
                state["errors"].append({"type": "EvaluationError", "details": "No modules found in file"})
                state["logs"].append("No modules detected in evaluation")
                return state
            state["python_modules"] = modules
        else:
            state["errors"].append({"type": "EvaluationError", "details": f"Unexpected modules type: {type(modules)}"})
            state["logs"].append(f"Evaluation returned unexpected module type")
            return state
        
        state["logs"].append("Evaluated file")
    except Exception as e:
        state["errors"].append({"type": "EvaluationError", "details": str(e)})
        state["logs"].append(f"Evaluation failed: {e}")
    return state

def resolve_modules_node(state: PLLMState) -> PLLMState:
    try:
        if not state["python_modules"]:
            state["errors"].append({"type": "ResolutionError", "details": "No modules to resolve"})
            state["logs"].append("No modules to resolve")
            return state
        
        python_deps = pypi.check_module_name(list(state["python_modules"].keys()))
        if not python_deps:
            state["errors"].append({"type": "ResolutionError", "details": "No valid modules after filtering"})
            state["logs"].append("No valid modules after filtering")
            return state
        
        state["python_modules"] = {mod: "" for mod in python_deps}

        # Dynamic module version resolution using PyPIQuery + OllamaHelper
        modules_list, state["python_version"] = cached_get_module_specifics({
            "python_modules": list(state["python_modules"].keys()),
            "python_version": state["python_version"]
        })
        state["python_modules"] = ollama_helper.get_module_versions({
            "python_modules": modules_list,
            "python_version": state["python_version"]
        })

        # Clean and sanitize module keys and versions
        cleaned_modules = {}
        for mod, ver in list(state["python_modules"].items()):
            # Extract module name if version is in the key (e.g., "jsonschema==4.15.1" -> "jsonschema")
            clean_mod = mod.split("==")[0].split(">=")[0].split("<=")[0].split("!=")[0].strip()
            clean_ver = str(ver).strip() if ver else ""
            
            # Validate version format
            if clean_ver and clean_ver.lower() != "none" and is_valid_version(clean_ver):
                cleaned_modules[clean_mod] = clean_ver
            else:
                cleaned_modules[clean_mod] = ""
        
        state["python_modules"] = cleaned_modules

        state["logs"].append("Modules resolved")
    except Exception as e:
        state["errors"].append({"type": "ResolutionError", "details": str(e)})
    return state

def validate_dependencies_node(state: PLLMState) -> PLLMState:
    try:
        if not state["python_modules"]:
            state["errors"].append({
                "type": "ValidationError",
                "details": "No modules to validate"
            })
            state["build_success"] = False
            return state
        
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

        # Dynamic Dockerfile creation with resolved versions
        docker_helper.create_dockerfile({
            "python_version": state["python_version"],
            "python_modules": state["python_modules"]
        }, state["file_path"])

        result = docker_helper.build_dockerfile(state["file_path"])
        if result and isinstance(result, tuple):
            success, _, error, error_type = result
        else:
            success, error, error_type = True, "", None

        state["build_success"] = bool(success)
        if not state["build_success"]:
            state["errors"].append({"type": error_type or "BuildError", "details": error or "Unknown"})
        else:
            state["logs"].append("Docker build successful")
    except Exception as e:
        state["errors"].append({"type": "BuildError", "details": str(e)})
    return state

def run_container_node(state: PLLMState) -> PLLMState:
    try:
        output = docker_helper.run_container_test()
        error_type, details = ollama_helper.process_error(
            output, state["errors"],
            {"python_modules": state["python_modules"], "python_version": state["python_version"]}
        )
        state["run_success"] = error_type is None or error_type == "None"
        if not state["run_success"]:
            state["errors"].append({"type": error_type, "details": details})
    except Exception as e:
        state["errors"].append({"type": "RunError", "details": str(e)})
    return state

def handle_error_node(state: PLLMState) -> PLLMState:
    if state["iteration"] >= state["max_iterations"]:
        return state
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
    current_signature = {"modules": state["python_modules"].copy(), "python_version": state.get("python_version")}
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
        if "django" in last_error.get("details", ""):
            state["logs"].append("Upgrading Python version to 3.8 due to Django compatibility requirements")
            state["python_version"] = "3.8"
            # Reset versions to re-resolve with new Python version
            for mod in state["python_modules"]:
                state["python_modules"][mod] = ""
        else:
            state["logs"].append("Resetting all module versions")
            for mod in state["python_modules"]:
                state["python_modules"][mod] = ""
    elif error_type in ["SyntaxError", "NameError"]:
        state["logs"].append("Code-level error detected → stopping")
        state["iteration"] = state["max_iterations"]
        return state
    elif error_type == "BuildError" and "django" in last_error.get("details", ""):
        state["logs"].append("Upgrading Python version to 3.8 due to Django compatibility requirements")
        state["python_version"] = "3.8"
        # Reset versions to re-resolve with new Python version
        for mod in state["python_modules"]:
            state["python_modules"][mod] = ""
    elif error_type == "BuildError" and "Ignored the following versions that require a different python version" in last_error.get("details", ""):
        import re
        match = re.search(r'Requires-Python\s*([><=]+)\s*(\d+\.\d+)', last_error["details"])
        if match:
            op, ver = match.groups()
            current_minor = float(state["python_version"].split('.')[-1])
            required_minor = float(ver.split('.')[-1])
            if op == ">=" and required_minor > current_minor:
                new_ver = f"3.{int(required_minor)}"
                state["logs"].append(f"Upgrading Python version to {new_ver} due to module requirements")
                state["python_version"] = new_ver
                # Reset versions to re-resolve with new Python version
                for mod in state["python_modules"]:
                    state["python_modules"][mod] = ""
            else:
                state["logs"].append("Python version requirement detected but not upgraded")
        else:
            state["logs"].append("Could not parse required Python version from error")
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
        lambda state: "log" if state["run_success"] or state["iteration"] >= state["max_iterations"] else "handle_error"
    )
    graph.add_conditional_edges(
        "handle_error",
        lambda state: "log" if state["iteration"] >= state["max_iterations"] else "resolve"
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
    base_modules = safe_base_modules(candidate_base_modules) or \
                   safe_base_modules(os.path.join(os.getcwd(), "modules")) or \
                   safe_base_modules(os.path.expanduser("~/.custom_pllm/modules"))
    if base_modules is None:
        raise PermissionError("No writable modules directory found.")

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
        "failure_memory": [],
        "attempted_fixes": [],
        "last_error_count": -1
    }

    graph = create_pllm_graph()
    graph.invoke(initial_state)

if __name__ == "__main__":
    main()