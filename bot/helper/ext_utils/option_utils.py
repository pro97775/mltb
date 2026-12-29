from ast import (
    Constant,
    Name,
    NodeTransformer,
    copy_location,
    fix_missing_locations,
    literal_eval,
    parse,
)


class _FloatInfinity(NodeTransformer):
    def visit_Call(self, node):
        if (
            isinstance(node.func, Name)
            and node.func.id == "float"
            and len(node.args) == 1
            and not node.keywords
            and isinstance(node.args[0], Constant)
            and isinstance(node.args[0].value, str)
            and node.args[0].value.lower()
            in {"inf", "+inf", "infinity", "+infinity", "-inf", "-infinity"}
        ):
            return copy_location(
                Constant(-float("inf") if node.args[0].value.startswith("-") else float("inf")),
                node,
            )
        return self.generic_visit(node)


def safe_literal_eval(value):
    expression = parse(value, mode="eval")
    expression = _FloatInfinity().visit(expression)
    fix_missing_locations(expression)
    return literal_eval(expression)
