"""Type parameter generation and reified type arguments of generated calls."""
from collections.abc import Iterator

import pytest

from src import utils as ut
from src.generators import utils as gu
from src.generators.config import cfg
from src.generators.generator import Generator
from src.ir import ast, kotlin_types as kt, types as tp
from src.ir.context import Context


@pytest.fixture(autouse=True)
def random_state() -> Iterator[None]:
    state = ut.random.r.getstate()
    ut.random.r.seed(20092)
    try:
        yield
    finally:
        ut.random.r.setstate(state)


def make_generator() -> Generator:
    generator = Generator('kotlin')
    generator.context = Context()
    return generator


@pytest.mark.parametrize("count", [1, 2, 3, 4])
def test_requested_type_parameter_count_may_exceed_limit(monkeypatch, count):
    # `_create_type_params_from_etype` asks for one type parameter per type
    # variable of the expected type, e.g. three for `Function2<A, B, C>`.
    monkeypatch.setattr(cfg.limits, 'max_type_params', 2)
    generator = make_generator()
    for _ in range(20):
        type_params = generator.gen_type_params(count=count)
        assert count <= len(type_params) <= max(count, 2)


def test_no_type_parameters_without_limit_or_count(monkeypatch):
    monkeypatch.setattr(cfg.limits, 'max_type_params', 0)
    generator = make_generator()
    for _ in range(20):
        assert generator.gen_type_params() == []


def _record_expr_types(monkeypatch, generator) -> list[tp.Type]:
    recorded = []

    def generate_expr(expr_type=None, *args, **kwargs):
        recorded.append(expr_type)
        return ast.BottomConstant(expr_type)

    monkeypatch.setattr(generator, 'generate_expr', generate_expr)
    return recorded


def _is_function_type(t: tp.Type) -> bool:
    return t.name.startswith('Function')


def test_unit_body_ends_with_expression_of_non_function_type(monkeypatch):
    # The last expression of a Unit body has no expected type, so a
    # reference to a generic function there cannot infer its type arguments.
    generator = make_generator()
    recorded = _record_expr_types(monkeypatch, generator)
    for _ in range(200):
        generator._gen_func_body(generator.bt_factory.get_void_type())
    assert recorded
    assert not any(_is_function_type(t) for t in recorded)


def test_kotlin_equality_operands_are_not_functions(monkeypatch):
    generator = make_generator()
    recorded = _record_expr_types(monkeypatch, generator)
    for _ in range(200):
        generator.gen_equality_expr(generator.bt_factory.get_boolean_type())
    assert not any(_is_function_type(t) for t in recorded)


def _function(name: str, type_params: list[tp.TypeParameter]):
    return ast.FunctionDeclaration(
        name, [], kt.Integer, ast.IntegerConstant(1, kt.Integer),
        ast.FunctionDeclaration.FUNCTION, type_parameters=type_params,
        is_inline=True, visibility=ast.Visibilities.PUBLIC,
    )


def test_func_call_falls_back_to_callee_without_reified_parameters(
        monkeypatch):
    # A reified type parameter bounded by a non-reified one in scope has no
    # reifiable type argument; retrying never helps, so the last attempt must
    # generate a callee without reified type parameters.
    outer = tp.TypeParameter("Q")
    generated_with = []

    def gen_matching_func(etype, not_void=False, signature=False):
        prob = cfg.prob.reified_type_parameters
        generated_with.append(prob)
        t_param = tp.TypeParameter("F_A", bound=outer, reified=prob > 0)
        func = _function("helper", [t_param])
        return gu.AttrAccessInfo(None, {}, func, {t_param: outer})

    monkeypatch.setattr(cfg.prob, 'reified_type_parameters', 0.8)
    generator = make_generator()
    monkeypatch.setattr(generator, '_get_matching_function_declarations',
                        lambda etype, subtype: [])
    monkeypatch.setattr(generator, '_get_matching_class',
                        lambda *args, **kwargs: None)
    monkeypatch.setattr(generator, '_gen_matching_func', gen_matching_func)
    monkeypatch.setattr(generator, '_gen_fresh_receiver',
                        lambda type_fun, only_leaves: None)

    call = generator._gen_func_call(outer)

    assert generated_with == [0.8, 0.8, 0.8, 0]
    assert cfg.prob.reified_type_parameters == 0.8
    assert call.func == "helper"
    assert call.type_args == [outer]
