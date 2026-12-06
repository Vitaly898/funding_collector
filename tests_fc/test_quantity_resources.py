"""Pure numeric representation limits; no SDK, network or order execution."""
from decimal import Decimal as D
from types import SimpleNamespace as NS

import pytest

from funding_collector.domain import Reject, exact_sum
from funding_collector.stepwise import QuantityPlan


@pytest.mark.parametrize('values', [
    ['1', '1E-10000'], ['1E10000'], ['0E-10000'],
    ['1E2048', '1E-2048'], ['1' * 4097],
])
def test_exact_sum_rejects_resource_representation(values):
    # The pre-fix RED uses only small, safe expansions, never billion exponents.
    with pytest.raises(Reject, match='^decimal representation exceeds resource limit$'):
        exact_sum(values)


@pytest.mark.parametrize('size_step,min_size', [
    ('1E-10000', '1'), ('1E10000', '1'),
    ('1', '1E-10000'), ('1', '1E10000'),
    ('1E-2048', '1E2048'),
])
def test_quantity_plan_rejects_resource_metadata(size_step, min_size):
    market = NS(size_step=D(size_step), min_size=D(min_size))
    with pytest.raises(Reject, match='^decimal representation exceeds resource limit$'):
        QuantityPlan('2', '1', (market,))


@pytest.mark.parametrize('operation', [
    "exact_sum(['1', '1E-1000000000'])",
    "exact_sum(['0', '1E-1000000000'])",
    "exact_sum(['1E1000000000'])",
    "exact_sum(['0E1000000000'])",
    "exact_sum(['0E-1000000000'])",
    "QuantityPlan('1E1000000000', '1E1000000000')",
    "QuantityPlan('1', '1E-1000000000')",
    "QuantityPlan('2', '1', [NS(size_step=D('1E-1000000000'), min_size=D('1'))])",
    "QuantityPlan('2', '1', [NS(size_step=D('1E1000000000'), min_size=D('1'))])",
    "QuantityPlan('2', '1', [NS(size_step=D('1'), min_size=D('1E-1000000000'))])",
    "QuantityPlan('2', '1', [NS(size_step=D('1'), min_size=D('1E1000000000'))])",
])
def test_guarded_billion_exponents_in_bounded_child(operation):
    # Added only AFTER the small RED→GREEN guards. Even a regression cannot
    # exhaust the test host: each pure child has 256 MiB AS and a 2-second limit.
    import subprocess
    import sys
    code = '''
import resource
resource.setrlimit(resource.RLIMIT_AS, (256 * 1024 * 1024, 256 * 1024 * 1024))
from decimal import Decimal as D
from types import SimpleNamespace as NS
from funding_collector.domain import Reject, exact_sum
from funding_collector.stepwise import QuantityPlan
try:
    ''' + operation + '''
except Reject as exc:
    assert str(exc) == 'decimal representation exceeds resource limit'
else:
    raise AssertionError('missing resource guard')
'''
    result = subprocess.run([sys.executable, '-c', code], capture_output=True,
                            text=True, timeout=2)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize('value', ['NaN', 'sNaN', 'Infinity', '-Infinity'])
def test_all_decimal_inputs_are_finite(value):
    with pytest.raises(Reject):
        exact_sum([D(value)])
    with pytest.raises(Reject):
        QuantityPlan('2', '1', [NS(size_step=D(value), min_size=D('1'))])
    with pytest.raises(Reject):
        QuantityPlan('2', '1', [NS(size_step=D('1'), min_size=D(value))])


def test_representation_boundary_and_carry():
    assert exact_sum(['1E-4095']) == D('1E-4095')
    assert exact_sum(['1E4095']) == D('1E4095')
    assert exact_sum(['9' * 4096]) == D('9' * 4096)
    with pytest.raises(Reject, match='resource limit'):
        exact_sum(['9' * 4096, '1'])
    # Same small API precision may be expressed with redundant trailing zeros.
    plan = QuantityPlan('2', '1', [NS(size_step=D('0.0100'), min_size=D('0.001'))])
    assert len(plan) == 2 and plan[-1] == D('1')


def test_quantity_plan_preserves_48_char_18_fraction_policy():
    from decimal import localcontext
    from funding_collector.stepwise import INDEPENDENT, quantities
    whole = '12345678901234567890123456789'
    tiny = '.000000000000000001'
    total = whole + tiny
    assert len(total) == 48
    with localcontext() as ctx:
        ctx.prec = 3
        plan = quantities(dict(mode=INDEPENDENT, total_target=total, per_order_step=whole),
                          [NS(size_step=D(tiny), min_size=D(tiny))])
        assert len(plan) == 2
        assert plan[0] == D(whole) and plan[-1] == D(tiny)
        assert exact_sum(plan) == D(total)
        assert exact_sum([plan[-1].copy_negate()]) == D(tiny).copy_negate()
        assert ctx.prec == 3
