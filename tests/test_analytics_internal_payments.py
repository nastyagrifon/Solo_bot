"""Денежные суммы аналитики считают только настоящие оплаты.

Внутренние начисления (admin, cashback, referral, coupon, daily_bonus) лежат в
той же таблице платежей; без фильтра админское начисление выглядит продажей.
SQLAlchemy в тестовом окружении нет, поэтому проверяем исходник через ast:
каждый ``.where(...)`` над ``func.sum(Payment.amount)`` и над полями ``Payment``
(счётчики, доля успешных) обязан исключать внутренние системы.
Запуск из корня проекта: ``python3 -m unittest tests.test_analytics_internal_payments``
"""

import ast
import pathlib
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
FILES = [
    ROOT / "database" / "analytics" / name
    for name in ("base.py", "overview.py", "revenue.py", "audience.py", "retention.py", "audit.py", "bonus.py")
]


def _is_amount_sum(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "sum"
        and len(node.args) == 1
        and ast.unparse(node.args[0]) == "Payment.amount"
    )


def _is_internal_filter(node: ast.AST, aliases: set[str]) -> bool:
    if isinstance(node, ast.Name):
        return node.id in aliases
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "notin_"
        and ast.unparse(node.func.value) == "Payment.payment_system"
        and [ast.unparse(a) for a in node.args] == ["INTERNAL_SYSTEMS"]
    )


def _check(path: pathlib.Path) -> tuple[int, list[str]]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    # имена вида ``real = Payment.payment_system.notin_(INTERNAL_SYSTEMS)``
    aliases = {
        t.id
        for n in ast.walk(tree)
        if isinstance(n, ast.Assign) and _is_internal_filter(n.value, set())
        for t in n.targets
        if isinstance(t, ast.Name)
    }
    sums_total = sum(1 for n in ast.walk(tree) if _is_amount_sum(n))
    covered, bad = set(), []
    for n in ast.walk(tree):
        if not (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "where"):
            continue
        sums = [s for s in ast.walk(n.func.value) if _is_amount_sum(s)]
        covered.update(id(s) for s in sums)
        # любой запрос по платежам (суммы, счётчики, доля успешных) — только настоящие оплаты
        if not sums and not any(ast.unparse(a).startswith("Payment.") for a in n.args):
            continue
        if not any(_is_internal_filter(a, aliases) for a in n.args):
            bad.append(f"{path.name}:{n.lineno}")
    # sum в order_by после where: проверен тем же where
    for n in ast.walk(tree):
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in ("order_by", "group_by"):
            for s in ast.walk(n):
                if _is_amount_sum(s) and s not in ast.walk(n.func.value):
                    covered.add(id(s))
    uncovered = sums_total - len(covered)
    if uncovered > 0:
        bad.append(f"{path.name}: {uncovered} sum(Payment.amount) без where")
    return sums_total, bad


class AnalyticsExcludesInternalPayments(unittest.TestCase):
    def test_every_amount_sum_filters_internal_systems(self):
        total, bad = 0, []
        for path in FILES:
            n, b = _check(path)
            total += n
            bad += b
        self.assertGreater(total, 0, "не нашёл ни одной суммы — тест ничего не проверяет")
        self.assertEqual(bad, [], "суммы платежей без исключения внутренних начислений")

    def test_admin_is_internal(self):
        consts = ast.parse((ROOT / "core" / "constants.py").read_text(encoding="utf-8"))
        excluded = next(
            ast.literal_eval(n.value)
            for n in consts.body
            if isinstance(n, ast.Assign) and any(getattr(t, "id", "") == "PAYMENT_SYSTEMS_EXCLUDED" for t in n.targets)
        )
        for system in ("admin", "cashback", "referral", "coupon", "daily_bonus"):
            self.assertIn(system, excluded)


if __name__ == "__main__":
    unittest.main()
