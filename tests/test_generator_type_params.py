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


def _function(name: str, type_params: list[tp.TypeParameter]):
    return ast.FunctionDeclaration(
        name, [], kt.Integer, ast.IntegerConstant(1, kt.Integer),
        ast.FunctionDeclaration.FUNCTION, type_parameters=type_params,
        is_inline=True, visibility=ast.Visibilities.PUBLIC,
    )


def _generic_ref() -> ast.FunctionReference:
    t_param = tp.TypeParameter("F_A")
    signature = kt.FunctionType(0).new([kt.Integer])
    return ast.FunctionReference("helper", None, signature,
                                 target_decl=_function("helper", [t_param]))


def _plain_ref() -> ast.FunctionReference:
    signature = kt.FunctionType(0).new([kt.Integer])
    return ast.FunctionReference("helper", None, signature,
                                 target_decl=_function("helper", []))


def test_references_to_generic_functions_become_lambdas():
    # Without an expected type, Kotlin cannot infer the type arguments of
    # `::helper` when `helper` is generic, also as the value of an `if`.
    generator = make_generator()
    plain = _plain_ref()
    assert generator._without_generic_func_refs(plain) is plain
    assert isinstance(generator._without_generic_func_refs(_generic_ref()),
                      ast.Lambda)
    cond = ast.Conditional(
        ast.BooleanConstant('true'),
        ast.Block([ast.IntegerConstant(1, kt.Integer), _generic_ref()]),
        ast.Block([plain]),
        kt.FunctionType(0).new([kt.Integer]))
    assert generator._without_generic_func_refs(cond) is cond
    assert isinstance(cond.true_branch.body[0], ast.IntegerConstant)
    assert isinstance(cond.true_branch.body[-1], ast.Lambda)
    assert cond.false_branch.body[-1] is plain


def test_kotlin_equality_operands_have_no_generic_references(monkeypatch):
    generator = make_generator()
    monkeypatch.setattr(generator, 'generate_expr',
                        lambda *args, **kwargs: _generic_ref())
    expr = generator.gen_equality_expr(generator.bt_factory.get_boolean_type())
    assert isinstance(expr.lexpr, ast.Lambda)
    assert isinstance(expr.rexpr, ast.Lambda)


def test_reified_type_parameter_is_not_bounded_by_outer_type_parameter(
        monkeypatch):
    # `inline fun <reified F_A : Q>` with Q of the enclosing class: only Q
    # and `Nothing` satisfy the bound, and neither is reifiable.
    monkeypatch.setattr(cfg.limits, 'max_type_params', 1)
    monkeypatch.setattr(cfg.prob, 'bounded_type_parameters', 1)
    monkeypatch.setattr(cfg.prob, 'reified_type_parameters', 1)
    generator = make_generator()
    picked = []

    def select_type(*args, exclude_type_vars=False, **kwargs):
        picked.append(exclude_type_vars)
        return kt.String if exclude_type_vars else tp.TypeParameter("Q")

    monkeypatch.setattr(generator, 'select_type', select_type)
    t_param, = generator.gen_type_params(count=1, for_function=True,
                                         for_inline_function=True)
    assert t_param.reified
    assert t_param.bound == kt.String
    assert picked == [False, True]


def test_bounds_satisfiable_by_reifiable_types():
    outer = tp.TypeParameter("Q")
    sibling = tp.TypeParameter("F_A", bound=kt.String)
    sibling_of_outer = tp.TypeParameter("F_B", bound=outer)
    siblings = [sibling, sibling_of_outer]
    assert not Generator._bound_not_reifiable(kt.String, siblings)
    assert not Generator._bound_not_reifiable(sibling, siblings)
    assert Generator._bound_not_reifiable(outer, siblings)
    # `<F_B : Q, reified F_C : F_B>`: F_C is bounded by Q as well.
    assert Generator._bound_not_reifiable(sibling_of_outer, siblings)


def test_no_type_parameters_for_inline_functions_without_limit(monkeypatch):
    monkeypatch.setattr(cfg.limits, 'max_type_params', 0)
    monkeypatch.setattr(cfg.prob, 'parameterized_inline_functions', 1)
    generator = make_generator()
    for _ in range(20):
        func = generator.gen_func_decl(kt.Integer, not_void=True)
        assert func.is_inline
        assert func.type_parameters == []


@pytest.mark.parametrize("projected", [False, True])
def test_no_explicit_type_arguments_against_captured_bound(projected):
    # class Foo<T> { fun <F : Box<T>> get(): Box<T> }
    # On `o: Foo<out String>`, Kotlin sees the bound `Box<CapturedType(out
    # String)>`, which no explicit type argument of `o.get<...>()` except
    # `Nothing` satisfies.
    t = tp.TypeParameter("T")
    box = tp.TypeConstructor("Box", [tp.TypeParameter("X")])
    f = tp.TypeParameter("F_A", bound=box.new([t]))
    get = ast.FunctionDeclaration(
        "get", [], box.new([t]), ast.BottomConstant(box.new([t])),
        ast.FunctionDeclaration.CLASS_METHOD, type_parameters=[f],
        visibility=ast.Visibilities.PUBLIC)
    foo = ast.ClassDeclaration("Foo", [], ast.ClassDeclaration.REGULAR,
                               functions=[get], type_parameters=[t],
                               is_final=True)
    receiver_targ = tp.WildCardType(kt.String, tp.Covariant) if projected \
        else kt.String
    receiver = ast.VariableDeclaration(
        "o", ast.BottomConstant(None),
        var_type=foo.get_type().new([receiver_targ]))
    generator = make_generator()
    generator.context.add_class(ast.GLOBAL_NAMESPACE, foo.name, foo)
    generator.context.add_func(ast.GLOBAL_NAMESPACE + (foo.name,),
                               get.name, get)
    generator.context.add_var(ast.GLOBAL_NAMESPACE, receiver.name, receiver)
    etype = box.new([receiver_targ])
    found = generator._get_matching_objects(etype, subtype=False,
                                            attr_name='functions')
    assert [info.attr_decl for info in found] == ([] if projected else [get])
