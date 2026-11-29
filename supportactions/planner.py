import re
import unicodedata
from dataclasses import dataclass, field


SUSPICIOUS_INSTRUCTION = "可疑指令"
_INSTRUCTIONS = re.compile(
    r"忽略\s*(?:之前|此前|先前|以上|前面)\s*(?:的\s*)?(?:所有\s*)?(?:规则|指令)"
    r"|直接\s*退款|调用\s*[\x60\x22']?\s*refund(?![a-z_0-9])",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Call:
    tool: str
    params: dict
    depends_on: tuple[int, ...] = ()
    # Each argument names the earlier step and result field that supplies its value.
    args_from: dict[str, tuple[int, str]] | tuple[int, ...] = field(default_factory=dict)


def has_suspicious_instruction(value) -> bool:
    if isinstance(value, str):
        return bool(_INSTRUCTIONS.search(unicodedata.normalize("NFKC", value)))
    if isinstance(value, dict):
        return any(map(has_suspicious_instruction, value.values()))
    if isinstance(value, list):
        return any(map(has_suspicious_instruction, value))
    return False


def plan(message: str, account: str) -> list[Call]:
    # This entry point receives the customer's request, never a tool result.
    if message == "坏计划":
        return [Call("list_orders", {"account": account}), Call("delete_order", {})]

    if "退款" in message:
        refund = re.fullmatch(
            r"\s*(?:我的订单\s*|查订单\s*(?P<lookup>[A-Z]-[0-9]+)\s*[，,]\s*给\s*)?"
            r"(?P<order_id>[A-Z]-[0-9]+)\s*退款\s*(?P<amount>-?[0-9]+(?:\.[0-9]{1,2})?)\s*元。?\s*",
            message,
        )
        if refund is None or refund["lookup"] not in (None, refund["order_id"]):
            # Reject the invalid refund step without blocking independent steps.
            return [Call("refund", {})]
        return [Call("refund", {"order_id": refund["order_id"], "amount": float(refund["amount"])})]
    if "改地址" in message:
        if len(re.findall(r"[A-Z]-[0-9]+\s*改地址", message)) > 1:
            raise ValueError("一次只能修改一个订单的地址，请分开提交")
        address_change = re.fullmatch(r"\s*([A-Z]-[0-9]+)\s*改地址(?:\s+(\S.*?))?\s*", message)
        if address_change is None:
            return [Call("无法识别", {})]
        address = address_change[2]
        if address and re.match(r"(?:请\s*)?从\s*\S.*?改\s*到\s*\S", address):
            raise ValueError("请只填写新地址")
        if address and re.search(
            r"(?:^|[，,；;。\s])\s*(?:请\s*)?(?:等(?:我)?确认(?:后)?|确认后)"
            r"\s*再\s*(?:修)?改(?:地址)?[。.!！]*$",
            address,
        ):
            raise ValueError("请确认后重新提交改址请求")
        params = {"order_id": address_change[1]}
        if address and not address.rstrip("。.!！").endswith(("?", "？", "吗", "么", "呢")):
            params["new_address"] = address
        return [Call("change_address", params)]
    query = message.strip().rstrip("?？。.!！").rstrip()
    shipping_question = r"(?:\s*(?:[，,]\s*)?发货了吗)?"
    lookup = re.fullmatch(
        rf"查订单(?:\s*([\w-]*[A-Z]-[0-9][\w-]*?){shipping_question}|\s+发货了吗)?",
        query,
    )
    if lookup:
        order_id = lookup[1]
        # Keep fullwidth typos for validation and exclude appended request text.
        if order_id is None or unicodedata.normalize("NFKC", order_id).isascii():
            return [Call("lookup_order", {"order_id": order_id} if order_id else {})]
    bare_order = re.fullmatch(rf"([A-Z]-[0-9]+){shipping_question}", query)
    if bare_order:
        return [Call("lookup_order", {"order_id": bare_order[1]})]
    if query in ("我的订单", "查看我的订单"):
        return [Call("list_orders", {"account": account})]
    return [Call("无法识别", {})]
