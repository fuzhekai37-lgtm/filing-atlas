"""Attach the selected model transport to the original skill CLI in a child process."""
import argparse
from contextlib import ExitStack
import importlib
import importlib.util
import json
import os
from pathlib import Path
import re
import sys
import threading

from model_provider import ModelClient, ModelError

MODELED_SKILLS = {
    ("sec-risk-classify", "pipeline.py"),
    ("sec-risk-trends", "explain.py"),
    ("sec-product-growth", "analyze.py"),
    ("sec-product-risk", "associate.py"),
    ("sec-ai-adoption", "analyze.py"),
}


_event_lock = threading.Lock()

def _event(message):
    with _event_lock:
        print("AGENT_MODEL_EVENT " + json.dumps({"message":message},ensure_ascii=False), flush=True)


def _bind(stack, module, attribute, replacement):
    original = getattr(module, attribute)
    setattr(module, attribute, replacement)
    stack.callback(setattr, module, attribute, original)


def run_skill(script, arguments):
    """Translate a skill's existing CLI transport slot inside this one child process."""
    script = Path(script).resolve()
    which = (script.parent.parent.name,script.name)
    if which not in MODELED_SKILLS or script.parent.name!="scripts" or not script.is_file():
        raise ValueError("未识别的模型技能入口。")
    provider = os.environ["FILING_ATLAS_PROVIDER"]
    model = os.environ.get("FILING_ATLAS_MODEL")
    if not model or not re.fullmatch(r"[A-Za-z0-9._-]{1,128}",model):
        raise ModelError("本次运行未选择有效的模型。")
    # A reporting process launched by the skill does not inherit the model credential.
    client = ModelClient(provider, os.environ.pop("FILING_ATLAS_API_KEY"))
    client.choose_model(model)
    selected_model = model

    def call_model(prompt, model=None, backend=None, system=""):
        return client.complete(prompt, model or selected_model, system, _event)

    original_parse = argparse.ArgumentParser.parse_args

    def parse(parser, *args, **kwargs):
        parsed = original_parse(parser,*args,**kwargs)
        if hasattr(parsed,"backend"):
            if parsed.backend not in (None,"responses"):
                raise ValueError("运行器只接受本次研究所选的模型。")
            parsed.backend, parsed.model = provider, model
        return parsed

    with ExitStack() as stack:
        _bind(stack, sys, "argv", [str(script), *arguments])
        _bind(stack, sys, "path", [str(script.parent), *sys.path])
        _bind(stack, argparse.ArgumentParser, "parse_args", parse)
        if which[0] == "sec-risk-classify":
            risk = importlib.import_module("risk_model")
            _bind(stack, risk, "call_model", call_model)
        elif which[0] != "sec-risk-trends":
            io = importlib.import_module("model_io")
            original = io.make_call

            def transport(text, model):
                return json.dumps(call_model(text, model, system=io.SYSTEM), ensure_ascii=False)

            def make_call(cache_dir, backend, model):
                # Keep the original skill's atomic commit, model cache and response validation.
                return original(Path(cache_dir)/(provider+"-json-v1"), "responses", model)

            _bind(stack, io, "responses", transport)
            _bind(stack, io, "make_call", make_call)
        spec = importlib.util.spec_from_file_location("_filing_skill_main",script)
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        stack.callback(sys.modules.pop, spec.name, None)
        spec.loader.exec_module(module)
        if which[0]=="sec-risk-trends":
            _bind(stack, module, "load_backend", lambda _: call_model)
        module.main()


if __name__ == "__main__":
    if len(sys.argv)<3 or sys.argv[1]!="run":
        sys.exit("Usage: cli_runner.py run <skill-script> [skill arguments]")
    try:
        run_skill(sys.argv[2],sys.argv[3:])
    except (ModelError, ValueError) as exc:
        sys.exit(str(exc))
