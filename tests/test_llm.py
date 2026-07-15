"""Test LLM connectivity and correctness.

Usage:  cd alpha_lite && python tests/test_llm.py
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent))  # code/

ok = 0
fail = 0


def check(name: str, condition: bool, detail: str = ""):
    global ok, fail
    if condition:
        ok += 1
        print(f"  ✅ {name}")
    else:
        fail += 1
        print(f"  ❌ {name}{' — ' + detail if detail else ''}")


# ═══════════════════════════════════════════════════════════════════
#  TEST 1: Connectivity
# ═══════════════════════════════════════════════════════════════════
print("=" * 60)
print("TEST 1: DeepSeek connectivity (simple chat)")
print("=" * 60)

from alpha_lite.llm import DeepSeekLLM

llm = DeepSeekLLM()

try:
    response = llm.chat(
        system_prompt="你是一个助手，请用中文回答。",
        user_message="用一句话介绍你自己。",
        max_tokens=80,
    )
    check("连通正常", len(response) > 0)
    check("中文回复", any("\u4e00" <= c <= "\u9fff" for c in response),
          f"响应: {response[:80]}")
    print(f"  完整响应: {response[:200]}")
except Exception as e:
    check("连通正常", False, str(e))
    print(f"  错误: {e}")
    sys.exit(1)


# ═══════════════════════════════════════════════════════════════════
#  TEST 2: JSON structured output
# ═══════════════════════════════════════════════════════════════════
print("\n" + "=" * 60)
print("TEST 2: JSON structured output")
print("=" * 60)

try:
    result = llm.chat_json(
        system_prompt=(
            "你是一个股票分析师。请仅基于数据做出判断：看涨/看跌/中性。"
            "用中文回复，仅返回 JSON。"
        ),
        user_message=(
            "股票代码: PDD\n"
            "数据: ROE=25%, 营收增长=30%, D/E=0.3, 当前价格低于内在价值15%\n\n"
            '格式: {"signal":"bullish|bearish|neutral","confidence":0-100,"reasoning":"中文理由"}'
        ),
        max_tokens=300,
    )
    check("JSON 解析成功", isinstance(result, dict))
    signal = str(result.get("signal", "")).lower()
    check("signal 有效", signal in ("bullish", "bearish", "neutral"),
          f"实际: {signal}")
    check("confidence 有效", isinstance(result.get("confidence"), (int, float)),
          f"实际: {result.get('confidence')}")
    check("有 reasoning", bool(str(result.get("reasoning", "")).strip()),
          f"实际: {str(result.get('reasoning', ''))[:80]}")
    print(f"  解析结果: {result}")
except Exception as e:
    check("JSON 解析成功", False, str(e))
    print(f"  错误: {e}")


# ═══════════════════════════════════════════════════════════════════
#  TEST 3: Model identity
# ═══════════════════════════════════════════════════════════════════
print("\n" + "=" * 60)
print("TEST 3: Model identity check")
print("=" * 60)

try:
    identity = llm.chat(
        system_prompt="只回答模型名称和版本号。",
        user_message="What model and version are you?",
        max_tokens=50,
    )
    check("模型响应正常", len(identity) > 0)
    print(f"  模型自述: {identity}")
except Exception as e:
    check("模型响应正常", False, str(e))


# ═══════════════════════════════════════════════════════════════════
#  TEST 4: convenience functions
# ═══════════════════════════════════════════════════════════════════
print("\n" + "=" * 60)
print("TEST 4: Convenience functions (call_llm / call_llm_json)")
print("=" * 60)

from alpha_lite.llm import call_llm, call_llm_json

try:
    r1 = call_llm(
        system_prompt="你是助手，简短回答。",
        user_message="说'你好'",
        max_tokens=20,
    )
    check("call_llm 可用", len(r1) > 0, f"响应: {r1}")
except Exception as e:
    check("call_llm 可用", False, str(e))

try:
    r2 = call_llm_json(
        system_prompt="你是助手，返回 JSON。",
        user_message='返回 {"status":"ok"}',
        max_tokens=50,
    )
    check("call_llm_json 可用", isinstance(r2, dict), f"响应: {r2}")
except Exception as e:
    check("call_llm_json 可用", False, str(e))


# ═══════════════════════════════════════════════════════════════════
print("\n" + "=" * 60)
print(f"结果: {ok} 通过 / {ok + fail} 总计")
if fail == 0:
    print("全部测试通过 ✅")
else:
    print(f"{fail} 项失败 ❌")
print("=" * 60)
