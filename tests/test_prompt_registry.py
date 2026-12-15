"""Offline checks of the MCP decorators and served text, without importing the client."""

import ast
import re
import unittest
from pathlib import Path


SERVER = Path(__file__).resolve().parents[1] / "synthflow_mcp" / "server.py"
MODULE = ast.parse(SERVER.read_text(encoding="utf-8"))


def registered(kind):
    functions = {}
    for fn in MODULE.body:
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for dec in fn.decorator_list:
            if not isinstance(dec, ast.Call) or ast.unparse(dec.func) != f"mcp.{kind}":
                continue
            options = {kw.arg: kw.value for kw in dec.keywords}
            name = fn.name
            if kind == "resource":
                name = ast.literal_eval(dec.args[0])
            elif "name" in options:
                name = ast.literal_eval(options["name"])
            functions[name] = fn
    return functions


def served_text(fn):
    """Include docstrings and literal parts of formatted prompts, excluding decorators."""
    return "\n".join(
        node.value
        for statement in fn.body
        for node in ast.walk(statement)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    )


TOOLS = registered("tool")
SURFACES = {**registered("prompt"), **registered("resource")}
INSTRUCTIONS = next(
    ast.literal_eval(node.value)
    for node in ast.walk(MODULE)
    if isinstance(node, ast.keyword) and node.arg == "instructions"
)


def parameters(tool):
    args = TOOLS[tool].args
    return {arg.arg for arg in args.args + args.kwonlyargs}


class PromptRegistryTests(unittest.TestCase):
    def test_every_prompt_and_resource_references_registered_tools(self):
        expected = {
            "setup_offhours_intake_agent": {
                "list_agents",
                "list_phone_numbers",
                "create_knowledge_base",
                "create_agent",
                "assign_agent_to_number",
                "get_agent",
                "get_phone_number",
            },
            "triage_recent_calls": {"list_calls", "get_call", "get_call_transcript"},
            "review_agent_performance": {
                "get_analytics",
                "list_agents",
                "list_calls",
                "get_call_transcript",
            },
            "synthflow://agents": {"list_agents"},
            "synthflow://phone_numbers": {"list_phone_numbers"},
            "synthflow://security-notes": {
                "create_agent",
                "update_agent",
                "get_call_transcript",
            },
        }
        self.assertEqual(SURFACES.keys(), expected.keys())
        fields = {field for tool in TOOLS for field in parameters(tool)}
        for name, fn in SURFACES.items():
            with self.subTest(name=name):
                refs = set(re.findall(r"\b[a-z]\w*_\w+\b", served_text(fn))) - fields
                # The JSON resources call the corresponding list methods directly.
                for node in ast.walk(fn):
                    if not isinstance(node, ast.Call):
                        continue
                    method = getattr(node.func, "attr", "")
                    if method.startswith("list_"):
                        refs.add(method)
                        self.assertIn(method, TOOLS)
                        kwargs = {kw.arg for kw in node.keywords}
                        self.assertLessEqual(kwargs, parameters(method))
                self.assertEqual(refs, expected[name])
                self.assertLessEqual(refs, TOOLS.keys())
        self.assertLessEqual({"agent_id", "limit"}, parameters("list_calls"))
        self.assertLessEqual(
            {"agent_id", "number_id"}, parameters("assign_agent_to_number")
        )
        self.assertIn("system_prompt", parameters("update_agent"))

    def test_create_agent_lists_name_first_and_all_required_arguments(self):
        text = served_text(SURFACES["setup_offhours_intake_agent"])
        self.assertIn("call create_agent with:", text)
        block = text.split("call create_agent with:", 1)[1].split("\n\n", 1)[0]
        fields = re.findall(r"^ *- (\w+): +\S", block, re.MULTILINE)
        args = TOOLS["create_agent"].args
        count = len(args.args) - len(args.defaults)
        required = {arg.arg for arg in args.args[:count]}
        self.assertEqual(fields[:1], ["name"])
        self.assertIn("system_prompt", fields)
        self.assertLessEqual(required, set(fields))
        self.assertLessEqual(set(fields), parameters("create_agent"))
        self.assertIn('agent_type: "inbound"', block)

    def test_instructions_reflect_supported_operations(self):
        self.assertNotIn("full access", INSTRUCTIONS.lower())
        self.assertIn("list and create knowledge bases", INSTRUCTIONS.lower())
        self.assertLessEqual(
            {
                "list_knowledge_bases",
                "create_knowledge_base",
                "initiate_call",
                "get_analytics",
            },
            TOOLS.keys(),
        )
        self.assertEqual(
            parameters("update_agent"), {"agent_id", "name", "system_prompt", "voice_id"}
        )
