import json
import sys

from RCAEval.agent.toolkit import CaseToolkit, TOOLS

SCHEMAS = {tool["name"]: tool["parameters"] for tool in TOOLS if tool["name"] != "submit"}
TYPES = {"integer": int, "string": str}
toolkit = CaseToolkit("/case")

for line in sys.stdin:
    request = json.loads(line)
    result = {"error": "无效的工具请求"}
    if isinstance(request, dict) and set(request) == {"tool", "args"}:
        name, arguments = request["tool"], request["args"]
        schema = SCHEMAS.get(name) if isinstance(name, str) else None
        if schema is not None and isinstance(arguments, dict):
            properties = schema["properties"]
            if set(schema.get("required", ())) <= arguments.keys() <= properties.keys() and all(
                type(value) is TYPES[properties[key]["type"]]
                and ("enum" not in properties[key] or value in properties[key]["enum"])
                for key, value in arguments.items()
            ):
                response = toolkit.call(name, arguments)
                # 上游错误可能回显查询值或文件系统异常。
                result = {"error": "查询失败"} if "error" in response else response
    print(json.dumps(result, default=str), flush=True)

