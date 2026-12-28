"""
This file includes the program generator.

Context:
    The context is composed of three types of declarations:
        * VariableDeclaration
        * FunctionDeclaration
        * ClassDeclaration
    In the generator, we add declarations to the context after creating their
    AST Nodes because only then we have generated all their values.
    This introduces an issue when we want to look up the context when
    creating subnodes. To solve this issue, we generate artificial nodes in
    `gen_func_decl` and `gen_class_decl`, which we delete before returning
    from those functions.

TODO: describe the generation steps.

TODOs:
    * Use a probabilities table.
"""
# pylint: disable=too-many-instance-attributes,too-many-arguments,dangerous-default-value
import functools
from collections import defaultdict
from contextlib import contextmanager
from copy import deepcopy
from enum import Enum
from collections.abc import Callable, Iterator, Mapping
from typing import DefaultDict, TypeAlias

from src import utils as ut
from src.generators import generators as gens
from src.generators import utils as gu
from src.generators.config import cfg
from src.ir import ast, types as tp, type_utils as tu, kotlin_types as kt
from src.ir.context import Context, NamespacePath
from src.ir.builtins import BuiltinFactory
from src.ir import BUILTIN_FACTORIES
from src.ir.data_structures import IncrementalDAGTransitiveClosure
from src.ir.generation_context import (
    CallContext, DefaultValueGeneration, ExprCallSite,
    FunctionBodyGeneration, FunctionCallParamGeneration, InliningSource,
    IrFunctionBodyStub, PublicApiInlineBody,
)
from src.modules.logging import Logger, log

from src.debug_tools import call_stack_tail

ContextDeclaration: TypeAlias = (
        ast.FunctionDeclaration | ast.ClassDeclaration | ast.VariableDeclaration |
        ast.FieldDeclaration | ast.ParameterDeclaration | ast.Lambda
)
CallableValueExpr: TypeAlias = ast.Lambda | ast.FunctionReference
ExpressionGenerator: TypeAlias = Callable[[tp.Type], ast.Expr]
EscalationLog: TypeAlias = dict[str, str | list[str] | tuple[str, ...]]


class _ReceiverClassification(str, Enum):
    NOT_RECEIVER = "NOT_RECEIVER"
    EFFECTIVELY_FINAL = "EFFECTIVELY_FINAL"
    CANT_DISPROVE_FINAL = "CANT_DISPROVE_FINAL"
    OPEN_REGULAR = "OPEN_REGULAR"
    INTERFACE_OR_ABSTRACT = "INTERFACE_OR_ABSTRACT"


class Generator:
    def __init__(self,
                 language: str,
                 options: Mapping[str, int | bool] = {},
                 logger: Logger | None = None,
                 target_module: str | None = None) -> None:
        """
        Makes a generator object.

        :param language: Kotlin / Java / Groovy / Scala
        :param options: Configuration options (e.g., should we do metrics collection).
        :param logger: Attached logger object
        :param target_module: Module we're currently generating (for cross-module regime), e.g. `src.d2` is a module with klib `2.klib`.
        """
        assert language is not None, "You must specify the language"
        self.language: str = language
        self.logger: Logger | None = logger
        self.target_module: str | None = target_module
        self._direct_dependency_modules: frozenset[str] = frozenset()
        self.context: Context | None = None
        self.bt_factory: BuiltinFactory = BUILTIN_FACTORIES[language]
        self.depth: int = 1
        self._vars_in_context: DefaultDict[NamespacePath, int] = defaultdict(int)
        self._new_from_class: ast.ClassDeclaration | None = None
        self.namespace: NamespacePath = ast.GLOBAL_NAMESPACE
        self.enable_pecs: bool = language != 'kotlin'
        self.disable_variance_functions: bool = language == 'kotlin'
        self.escalations: list[EscalationLog] = []
        self.record_escalations: bool = not options.get("disable_metrics", False)

        # This flag is used for Java lambdas where local variables references
        # must be final.
        self._inside_java_lambda: bool = False

        self.function_type: type[tp.TypeConstructor] = type(
            self.bt_factory.get_function_type())
        self.function_types: list[tp.TypeConstructor] = self.bt_factory.get_function_types(
            cfg.limits.max_functional_params)

        self.ret_builtin_types: list[tp.Type] = self.bt_factory.get_non_nothing_types()
        self.builtin_types: list[tp.Type] = self.ret_builtin_types + \
                                            [self.bt_factory.get_void_type()]

        # In some case we need to use two namespaces. One for having access
        # to variables from scope, and one for adding new declarations.
        # In most cases one namespace is enough, but in cases like
        # `generate_expr` in `_gen_func_params_with_default` we need both
        # namespaces. To use one namespace we must model scope better.
        # Almost always declaration_namespace is set to None to be ignored
        self.declaration_namespace: NamespacePath | None = None
        self.int_stream: Iterator[int] = iter(range(1, 10000))
        self._in_super_call: bool = False
        # We use this data structure to store blacklisted classes, i.e.,
        # classes that are incomplete (we do not have the information regarding
        # their fields and functions yet). So, we avoid instantiating these
        # classes or using them as supertypes, because we do not have the
        # complete information about them.
        self._blacklisted_classes: set[str] = set()

        self.inline_functions: set[ast.FunctionDeclaration] = set()
        self.inline_call_graph: IncrementalDAGTransitiveClosure = \
            IncrementalDAGTransitiveClosure()
        # Track if we're currently inside an inline function body
        self._inside_inline_function: bool = False

    ### Entry Point Generators ###

    def generate(self, context: Context | None = None) -> ast.Program:
        """Generate a program.

        It first generates a number `n` top-level declarations,
        and then it generates the main function.
        """
        self.context = context or Context()
        current_module = self.context.target_module
        self._direct_dependency_modules = (
            frozenset({current_module})
            if current_module is not None else frozenset()
        )
        self.context.target_module = self.target_module
        self.inline_call_graph = IncrementalDAGTransitiveClosure()
        for _ in ut.random.range(cfg.limits.min_top_level,
                                 cfg.limits.max_top_level):
            self.gen_top_level_declaration()
        self.generate_main_func()
        return ast.Program(self.context, self.language)

    @staticmethod
    def _last_segment(name: str) -> str:
        _, declaration = ut.split_qualified_name(name)
        return declaration.rsplit('.', 1)[-1]

    def _gen_name(self, ident_type: str | None = None, for_param: bool = False,
                  name: str | None = None) -> str:
        """Generate a name, making qualified global names for this module
        when they can be used by different module"""
        name = gu.gen_identifier(ident_type) if name is None else name
        if for_param or self.namespace != ast.GLOBAL_NAMESPACE or not self.target_module:
            return name
        prefix = self.target_module + '.'
        return name if name.startswith(prefix) else prefix + name

    def gen_top_level_declaration(self) -> None:
        """Generate a top-level declaration and add it in the context.

        Top-level declarations are defined in the global scope.
        Top-level declarations can be:

        * Variable Declarations
        * Class Declarations
        * Function Declarations

        NOTE that a top-level declaration can generate more top-level
        declarations.
        """

        gen_func = ut.random.r.choices(
            population=[
                self.gen_variable_decl,
                self.gen_class_decl,
                self.gen_func_decl
            ],
            weights=[
                cfg.prob.top_level_declarations.variable_declaration,
                cfg.prob.top_level_declarations.class_declaration,
                cfg.prob.top_level_declarations.function_declaration,
            ]
        )[0]
        gen_func()

    def generate_main_func(self) -> ast.FunctionDeclaration:
        """Generate the main function.
        """

        initial_namespace = self.namespace
        self.namespace += ('main',)
        initial_depth = self.depth
        self.depth += 1
        main_func = ast.FunctionDeclaration(
            self._gen_name(name="main"),
            params=[],
            ret_type=self.bt_factory.get_void_type(),
            body=None,
            func_type=ast.FunctionDeclaration.FUNCTION)
        self._add_node_to_parent(self.namespace, main_func)
        expr = self.generate_expr()
        decls: list[ast.Declaration] = list(self.context.get_declarations(
            self.namespace, True).values())
        decls = [d for d in decls
                 if not isinstance(d, ast.ParameterDeclaration)]
        body = ast.Block(decls + [expr])
        main_func.body = body
        self.depth = initial_depth
        self.namespace = initial_namespace
        return main_func

    ### Generators ###

    ##### Declarations #####
    # FunctionDeclaration, ParameterDeclaration, ClassDeclaration,
    # FieldDeclaration, and VariableDeclaration

    def _remove_unused_type_params(self, type_params: list[tp.TypeParameter],
                                   params: list[ast.ParameterDeclaration],
                                   ret_type: tp.Type) -> None:
        """
        Remove function's type parameters that are not included in its
        signature.
        """

        def get_type_vars(t: tp.Type) -> list[tp.TypeParameter]:
            if t.is_type_var():
                return [t]
            return getattr(t, "get_type_variables", lambda x: [])(
                self.bt_factory
            )

        replaced = {}
        all_type_vars = []
        param_types = [p.get_type() for p in params]
        for t in param_types + [ret_type]:
            all_type_vars.extend(get_type_vars(t))

        for t_param in list(type_params):
            if t_param in all_type_vars:
                continue
            bound = t_param.get_bound_rec(self.bt_factory)
            type_vars = get_type_vars(t)
            if any(t in replaced for t in type_vars):
                bound = None
            if bound is None:
                bound = self.bt_factory.get_any_type()

            replaced[t_param] = bound
            self.context.remove_type(self.namespace, t_param.name)
            type_params.remove(t_param)

        for t_param in type_params:
            if t_param.bound:
                t_param.bound = tp.substitute_type(t_param.bound, replaced)

    def _set_initial_inlining_scope_for_inline_functions(self,
                                                         param: ast.ParameterDeclaration) -> None:
        if param.param_type.is_function_type():
            param.inlining_scope = ast.InliningScope.INLINE

    def _escalate_inline_param(self,
                               param: ast.ParameterDeclaration) -> None:
        param.inlining_scope = ast.InliningScope.NOINLINE

    def gen_func_decl(self,
                      etype: tp.Type | None = None,
                      not_void: bool = False,
                      class_is_final: bool = False,
                      func_name: str | None = None,
                      params: list[ast.ParameterDeclaration] | None = None,
                      abstract: bool = False,
                      is_interface: bool = False,
                      declared_as_override: bool = False,
                      inherits_param_with_default: bool = False,
                      type_params: list[tp.TypeParameter] | None = None,
                      namespace: NamespacePath | None = None,
                      visibility: ast.Visibility | None = None,
                      required_inline_call_source: (
                          tuple[ast.FunctionDeclaration, str | IrFunctionBodyStub] | None
                      ) = None
                      ) -> ast.FunctionDeclaration:
        """Generate a function declaration.

        This method is responsible for generating all types of function/methods,
        i.e. functions, class methods, nested functions. Furthermore, it also
        generates parameterized functions.

        Args:
            etype: expected return type.
            not_void: do not return void.
            class_is_final: function of a final class.
            func_name: function name.
            params: list of parameter declarations.
            abstract: function of an abstract class.
            is_interface: function of an interface.
            declared_as_override: function overrides an inherited function.
            inherits_param_with_default: function inherits parameter with a default value.
            type_params: list of type parameters for parameterized function.
            namespace: set explicit namespace.
            visibility: declare explicit visibility.
            required_inline_call_source: CallNode(ast.FunctionDeclaration, IrFunctionBodyStub) from
                _current_inline_source(). Pre-registers the edge before generating
                this function's body, so body generation can reject cycles.

        Returns:
            A function declaration node.
        """
        func_name = self._gen_name('lower', name=func_name)

        initial_namespace = self.namespace
        if namespace:
            self.namespace = namespace + (func_name,)
        else:
            self.namespace += (func_name,)
        initial_depth = self.depth
        self.depth += 1
        # Check if this function we want to generate is a class method, by
        # checking the name of the outer namespace. If we are in class then
        # the outer namespace begins with capital letter.
        class_method = (False if len(self.namespace) < 2 else
                        self._last_segment(self.namespace[-2])[0].isupper())
        # Check if this function we want to generate is a nested functions.
        # To do so, we want to find if the function is directly inside the
        # namespace of another function.
        # This is adhoc Visibilities.Local from Kotlin
        nested_function = (len(self.namespace) > 1 and
                           self.namespace[-2] != 'global' and
                           self._last_segment(self.namespace[-2])[0].islower())

        if visibility is None:
            if nested_function:
                # To protect from someone setting, 0 probability of unknowns, as local func can't be private/public
                visibility = ast.Visibilities.UNKNOWN
            else:
                weights = [
                    cfg.prob.function_visibility.public,
                    cfg.prob.function_visibility.private if not (
                        abstract or is_interface or declared_as_override or nested_function
                    ) else 0,
                    cfg.prob.function_visibility.not_specified,
                ]
                # If no allowed visibility has weight, leave it unspecified.
                visibility = ast.Visibilities.UNKNOWN
                if any(weights):
                    visibility = ut.random.r.choices(
                        population=[
                            ast.Visibilities.PUBLIC,
                            ast.Visibilities.PRIVATE,
                            ast.Visibilities.UNKNOWN,
                        ],
                        weights=weights,
                    )[0]
        else:
            if nested_function:
                assert visibility == ast.Visibilities.UNKNOWN, "Local functions can't be private/public"

        is_locally_open = (
                visibility.resolve() != ast.Visibilities.PRIVATE and
                (
                        abstract or
                        is_interface or
                        (
                                class_method and
                                (
                                    # In Kotlin all override methods are open, unless final is written
                                        (declared_as_override and ut.random.bool(
                                            1 - cfg.prob.class_methods_modality.override_final)) or
                                        # In Kotlin all ordinary methods are final, unless open is written
                                        (not declared_as_override and ut.random.bool(
                                            1 - cfg.prob.class_methods_modality.declaration_final))
                                )
                        )
                )
        )
        # All the functions that are inlineable are inlined
        # TODO: Note JVM supports local functions inside inline functions (just not inline)
        is_inline = (not abstract and
                     not nested_function and
                     not (class_method and not class_is_final) and
                     not inherits_param_with_default)

        prev_inside_java_lamdba = self._inside_java_lambda
        self._inside_java_lambda = nested_function and self.language == "java"
        # Type parameters of functions cannot be variant.
        # Also note that at this point, we do not allow a conflict between
        # type variable names of class and type variable names of functions.
        # TODO consider being less conservative.
        if not nested_function:
            if type_params is not None:
                for t_p in type_params:
                    # We add the types to the context.
                    self.context.add_type(self.namespace, t_p.name, t_p)
            else:
                # Type parameters of parameterized functions can be neither
                # covariant nor contravariant.
                # Inline functions have their own probability, which is exact:
                # `count=1` skips the coin flip of `gen_type_params`, and
                # would also override `max_type_params: 0`.
                if is_inline:
                    parameterized = (
                        cfg.limits.max_type_params > 0 and
                        ut.random.bool(
                            prob=cfg.prob.parameterized_inline_functions))
                else:
                    parameterized = ut.random.bool(
                        prob=cfg.prob.parameterized_functions)
                type_params = self.gen_type_params(
                    count=1 if is_inline else None,
                    with_variance=False,
                    blacklist=self._get_type_variable_names(),
                    for_function=True,
                    for_inline_function=is_inline
                ) if parameterized else []

        else:
            # Nested functions cannot be parameterized (
            # at least in Groovy, Java), because they are modeled as lambdas.
            type_params = []

        # Track if we're inside an inline function (for Kotlin local function restriction)
        # Must be set before generating params (default values may contain lambdas)
        # Notice: it's not that previous func was inside inline, but the previous state of the inside_inline, before we assign it
        prev_inside_inline = self._inside_inline_function
        if is_inline:
            self._inside_inline_function = True

        if params is None:
            params = (
                self._gen_func_params()
                if (
                        ut.random.bool(prob=0.25) or
                        self.language == 'java' or
                        self.language == 'groovy' and is_interface
                )
                else self._gen_func_params_with_default()
            )
        if is_inline:
            for p in params:
                self._set_initial_inlining_scope_for_inline_functions(p)
        ret_type = self._get_func_ret_type(params, etype, not_void=not_void)
        if is_interface or (abstract and ut.random.bool()):
            body, inferred_type = None, None
        else:
            # If we are going to generate a non-abstract method, we generate
            # a temporary body as a placeholder.
            body = ast.BottomConstant(ret_type)
        self._remove_unused_type_params(type_params, params, ret_type)
        func = ast.FunctionDeclaration(
            func_name, params, ret_type, body,
            func_type=(ast.FunctionDeclaration.CLASS_METHOD
                       if class_method
                       else ast.FunctionDeclaration.FUNCTION),
            is_final=not is_locally_open,
            is_inline=is_inline,
            inferred_type=None,
            type_parameters=type_params,
            inherits_param_with_default=inherits_param_with_default,
            visibility=visibility,
            override=declared_as_override
        )
        self._add_node_to_parent(self.namespace[:-1], func)
        for p in params:
            self.context.add_var(self.namespace, p.name, p)

        if func.is_inline:
            self.inline_functions.add(func)
            if required_inline_call_source is not None:
                target_node = (func, IrFunctionBodyStub())
                assert self.inline_call_graph.add_edge(
                    required_inline_call_source, target_node)

        # We generate default value expressions after func exists, so inline source
        # tracking works for inline functions with defaults calling other inline functions
        self._gen_param_defaults(func, params)

        if func.body is not None:
            body = self._gen_func_body(ret_type, func)
        func.body = body

        # Restores to the previous state, possibly clearing inline flag from generator if we exit all the inline functions
        self._inside_inline_function = prev_inside_inline
        self._inside_java_lambda = prev_inside_java_lamdba
        self.depth = initial_depth
        self.namespace = initial_namespace
        return func

    # Where

    def _gen_func_params_with_default(self) -> list[ast.ParameterDeclaration]:
        """Generate function parameters that may mark one for default.

        It will generate at most one parameter with a default value. (TODO: verify, seems not even before changes)
        """
        has_default = False
        params = []
        for _ in range(ut.random.integer(0, cfg.limits.fn.max_params)):
            param = self.gen_param_decl()
            if not has_default:
                has_default = ut.random.bool()
            if has_default:
                # Mark this param for default generation later
                # The reason it's done this way is that inline source tracking works correctly
                param._pending_default = True
            params.append(param)
        return params

    def _gen_param_defaults(self, func: ast.FunctionDeclaration,
                            params: list[ast.ParameterDeclaration]) -> None:
        """Generate default expressions for parameters marked with _pending_default.
        Split done as part of supporting cases like KT-88147
        """
        for param in params:
            if not getattr(param, '_pending_default', False):
                continue
            prev_decl_namespace = self.declaration_namespace
            self.declaration_namespace = self.namespace
            prev_namespace = self.namespace
            self.namespace = self.namespace[:-1]
            functional_param_of_inline_func = func.is_inline and param.get_type().is_function_type()
            # Can't become NOINLINE. Since params are generated before body.
            param_will_be_inlined = functional_param_of_inline_func and param.inlining_scope in (
                ast.InliningScope.INLINE, ast.InliningScope.CROSSINLINE)
            with self.context.call_contexts(
                    subtree_pushed_call_context=[
                        DefaultValueGeneration(func, param.name),  # impact whether _var_decls_allowed
                        InliningSource(func, param.name) if func.is_inline else None,
                        PublicApiInlineBody(func)  # must be added after KT-87975
                        if (
                                func.is_inline and
                                func.visibility.resolve().is_public_api
                        )
                        else None,
                    ]):
                if param_will_be_inlined:
                    with self._restricted_depth_generation(cfg.limits.inline_default_depth):
                        expr = self._gen_func_ref_lambda(param.get_type(),
                                                         only_leaves=(cfg.limits.inline_default_depth == 0))
                        # Also anonymous functions are possible here, but we don't have machinery yet to make them
                else:
                    with self._restricted_depth_generation(cfg.limits.ordinary_default_depth):
                        expr = self.generate_expr(param.get_type(),
                                                  only_leaves=(cfg.limits.ordinary_default_depth == 0))
            self.namespace = prev_namespace
            self.declaration_namespace = prev_decl_namespace
            param.default = expr
            del param._pending_default

    def gen_param_decl(self, etype: tp.Type | None = None) -> ast.ParameterDeclaration:
        """Generate a function Parameter Declaration.

        Args:
            etype: Parameter type.
        """
        name = self._gen_name('lower', for_param=True)
        if etype and etype.is_wildcard():
            bound = etype.get_bound_rec()
            param_type = bound or self.select_type(exclude_covariants=True)
        else:
            param_type = etype or self.select_type(exclude_covariants=True)
        param = ast.ParameterDeclaration(name, param_type)
        return param

    def gen_class_decl(self,
                       field_type: tp.Type | None = None,
                       fret_type: tp.Type | None = None,
                       not_void: bool = False,
                       type_params: list[tp.TypeParameter] | None = None,
                       class_name: str | None = None,
                       signature: tp.ParameterizedType | None = None,
                       required_inline_call_source: (
                           tuple[ast.FunctionDeclaration, str | IrFunctionBodyStub] | None
                       ) = None
                       ) -> ast.ClassDeclaration:
        """Generate a class declaration.

        It generates all type of classes (regular, abstract, interface),
        and it can also generate parameterized classes.

        Args:
            field_type: At least one field will have this type.
            fret_type: At least one function will return this type.
            not_void: Do not generate functions that return void.
            type_params: List with type parameters.
            class_name: Class name.
            signature: Generate at least one function with the given signature.
            required_inline_call_source: CallNode(ast.FunctionDeclaration, IrFunctionBodyStub) from
                _current_inline_source(). Pre-registers the edge before generating
                this function's body, so body generation can reject cycles.

        Returns:
            A class declaration node.
        """
        class_name = self._gen_name('capitalize', name=class_name)
        initial_namespace = self.namespace
        self.namespace += (class_name,)
        initial_depth = self.depth
        self.depth += 1
        class_type = gu.select_class_type(field_type is not None)
        is_final = ut.random.bool(cfg.prob.class_declaration_modality.declaration_final) and class_type == \
                   ast.ClassDeclaration.REGULAR
        type_params = type_params or self.gen_type_params(
            with_variance=self.language in ['kotlin', 'scala'])
        cls = ast.ClassDeclaration(
            class_name,
            class_type=class_type,
            superclasses=[],
            type_parameters=type_params,
            is_final=is_final,
            fields=[],
            functions=[]
        )
        self._add_node_to_parent(ast.GLOBAL_NAMESPACE, cls)
        self._blacklisted_classes.add(class_name)

        super_cls_info = self._select_superclass(
            class_type == ast.ClassDeclaration.INTERFACE)
        if super_cls_info:
            cls.superclasses = [super_cls_info.super_inst]
            cls.supertypes = [c.class_type for c in cls.superclasses]
        if not cls.is_interface():
            self.gen_class_fields(cls, super_cls_info, field_type)

        self.gen_class_functions(
            cls, super_cls_info, not_void, fret_type, signature,
            required_inline_call_source)
        self._blacklisted_classes.remove(class_name)
        self.namespace = initial_namespace
        self.depth = initial_depth
        return cls

    # Where

    def _select_superclass(self, only_interfaces: bool) -> gu.SuperClassInfo | None:
        """
        Select a superclass for a class.

        Args:
            only_interfaces: select an interface.

        Returns:
            SuperClassInfo object which includes: the super class declaration,
                its TypeVarMap, and a SuperClassInstantiation for the selected
                class.
        """

        current_cls = self.namespace[-1]

        def is_cls_candidate(cls: ast.ClassDeclaration) -> bool:
            # A class should not inherit from itself to avoid circular
            # dependency problems.
            if cls.name == current_cls:
                return False
            if cls.name in self._blacklisted_classes:
                return False
            if not self._allowed_by_explicit_imports_only_in_generation_paths_checker(cls):
                return False
            return not cls.is_final and (cls.is_interface()
                                         if only_interfaces else True)

        class_decls = [
            c for c in self.context.get_classes(self.namespace).values()
            if is_cls_candidate(c)
        ]
        if not class_decls:
            return None
        class_decl = ut.random.choice(class_decls)
        if class_decl.is_parameterized():
            cls_type, type_var_map = tu.instantiate_type_constructor(
                class_decl.get_type(),
                self.get_types(exclude_covariants=True,
                               exclude_contravariants=True,
                               exclude_arrays=True),
                enable_pecs=self.enable_pecs,
                disable_variance_functions=self.disable_variance_functions,
                only_regular=True,
            )
        else:
            cls_type, type_var_map = class_decl.get_type(), {}
        con_args = None if class_decl.is_interface() else []
        prev_super_call = self._in_super_call
        self._in_super_call = True
        for f in class_decl.fields:
            field_type = tp.substitute_type(f.get_type(), type_var_map)
            con_args.append(self.generate_expr(field_type,
                                               only_leaves=True))
        self._in_super_call = prev_super_call
        return gu.SuperClassInfo(
            class_decl,
            type_var_map,
            ast.SuperClassInstantiation(cls_type, con_args)
        )

    # And

    def gen_class_fields(self,
                         curr_cls: ast.ClassDeclaration,
                         super_cls_info: gu.SuperClassInfo | None,
                         field_type: tp.Type | None = None
                         ) -> list[ast.FieldDeclaration]:
        """Generate fields for a class.

        It also adds the fields in the context.

        Args:
            curr_cls: Current class declaration.
            super_cls_info: SuperClassInstantiation for curr_cls
            field_type: At least one field will have this type.

        Returns:
            A list of field declarations
        """
        max_fields = cfg.limits.cls.max_fields - 1 if field_type \
            else cfg.limits.cls.max_fields
        fields = []
        if field_type:
            fields.append(self.gen_field_decl(field_type, curr_cls.is_final, visibility=ast.Visibilities.PUBLIC))
        if not super_cls_info:
            for _ in range(ut.random.integer(0, max_fields)):
                fields.append(
                    self.gen_field_decl(class_is_final=curr_cls.is_final))
        else:
            overridable_fields = super_cls_info.super_cls \
                .get_overridable_fields()
            k = ut.random.integer(0, min(max_fields, len(overridable_fields)))
            if overridable_fields:
                chosen_fields = ut.random.sample(overridable_fields, k=k)
                for f in chosen_fields:
                    field_type = tp.substitute_type(
                        f.get_type(), super_cls_info.type_var_map)
                    new_f = self.gen_field_decl(field_type, curr_cls.is_final,
                                                add_to_parent=False, declared_as_override=True)
                    new_f.name = f.name
                    new_f.override = True
                    if f.is_immutable:
                        # val can be overridden by val or var
                        new_f.is_immutable = ut.random.bool(1 - cfg.prob.override_also_adding_setter)
                    else:
                        # var must be overridden by var
                        new_f.is_immutable = False
                    fields.append(new_f)
                    self._add_node_to_parent(self.namespace, new_f)
                max_fields = max_fields - len(chosen_fields)
            if max_fields < 0:
                return fields
            for _ in range(ut.random.integer(0, max_fields)):
                fields.append(
                    self.gen_field_decl(class_is_final=curr_cls.is_final))
        return fields

    # Where

    def _add_node_to_class(self, cls: ast.ClassDeclaration,
                           node: gu.AttributeDeclaration) -> None:
        if isinstance(node, ast.FunctionDeclaration):
            cls.functions.append(node)
            return

        if isinstance(node, ast.FieldDeclaration):
            cls.fields.append(node)
            return

        assert False, ('Trying to put a node in class other than a function',
                       ' and a field')

    def _add_node_to_parent(self, parent_namespace: NamespacePath,
                            node: ContextDeclaration) -> None:
        node_type = {
            ast.FunctionDeclaration: self.context.add_func,
            ast.ClassDeclaration: self.context.add_class,
            ast.VariableDeclaration: self.context.add_var,
            ast.FieldDeclaration: self.context.add_var,
            ast.ParameterDeclaration: self.context.add_var,
            ast.Lambda: self.context.add_lambda,
        }
        if parent_namespace == ast.GLOBAL_NAMESPACE:
            node_type[type(node)](parent_namespace, node.name, node)
            return
        parent = self.context.get_decl(parent_namespace[:-1],
                                       parent_namespace[-1])
        if parent and isinstance(parent, ast.ClassDeclaration):
            self._add_node_to_class(parent, node)

        node_type[type(node)](parent_namespace, node.name, node)

    # And

    def gen_class_functions(self,
                            curr_cls: ast.ClassDeclaration,
                            super_cls_info: gu.SuperClassInfo | None,
                            not_void: bool = False,
                            fret_type: tp.Type | None = None,
                            signature: tp.ParameterizedType | None = None,
                            required_inline_call_source: (
                                tuple[ast.FunctionDeclaration, str | IrFunctionBodyStub] | None
                            ) = None
                            ) -> list[ast.FunctionDeclaration]:
        """Generate methods for a class.

        If the method has a superclass, then it will try to implement any
        method that must be implemented (e.g., abstract methods in regular
        classes).

        Args:
            curr_cls: Current Class declaration
            super_cls_info: SuperClassInstantiation for curr_cls
            not_void: Do not create methods that return void.
            fret_type: At least one method will return this type.
            signature: Generate at least one function with the given signature.
            required_inline_call_source: CallNode(ast.FunctionDeclaration, IrFunctionBodyStub) from
                _current_inline_source(). Pre-registers the edge before generating
                this function's body, so body generation can reject cycles.
        """
        funcs = []
        max_funcs = cfg.limits.cls.max_funcs - 1 if fret_type \
            else cfg.limits.cls.max_funcs
        max_funcs = max_funcs - 1 if signature else max_funcs
        abstract = not curr_cls.is_regular()
        if fret_type:
            # This surface is only used to generate methods () -> T for global C(), to be used as val x: T = C().func()
            # outside of class methods, so we generate only public methods
            funcs.append(
                self.gen_func_decl(fret_type, not_void=not_void,
                                   class_is_final=curr_cls.is_final,
                                   abstract=abstract,
                                   is_interface=curr_cls.is_interface(),
                                   visibility=ast.Visibilities.PUBLIC,
                                   required_inline_call_source=required_inline_call_source))

        if signature:
            # Only public methods
            ret_type, params = self._gen_ret_and_paramas_from_sig(signature)
            funcs.append(
                self.gen_func_decl(ret_type, params=params, not_void=not_void,
                                   class_is_final=curr_cls.is_final,
                                   abstract=abstract,
                                   is_interface=curr_cls.is_interface(),
                                   visibility=ast.Visibilities.PUBLIC,
                                   required_inline_call_source=required_inline_call_source))
        if not super_cls_info:
            for _ in range(ut.random.integer(0, max_funcs)):
                funcs.append(
                    self.gen_func_decl(not_void=not_void,
                                       class_is_final=curr_cls.is_final,
                                       abstract=abstract,
                                       is_interface=curr_cls.is_interface()))
        else:
            abstract_funcs = []
            class_decls = self.context.get_classes(self.namespace).values()
            if curr_cls.is_regular():
                abstract_funcs = super_cls_info.super_cls \
                    .get_abstract_functions(class_decls)
                for f in abstract_funcs:
                    funcs.append(
                        self._gen_func_from_existing(
                            f,
                            super_cls_info.type_var_map,
                            curr_cls.is_final,
                            curr_cls.is_interface()
                        )
                    )
                max_funcs = max_funcs - len(abstract_funcs)
            overridable_funcs = super_cls_info.super_cls \
                .get_overridable_functions()
            abstract_funcs = {f.name for f in abstract_funcs}
            overridable_funcs = [f for f in overridable_funcs
                                 if f.name not in abstract_funcs]
            len_over_f = len(overridable_funcs)
            if len_over_f > max_funcs:
                return funcs
            k = ut.random.integer(0, min(max_funcs, len_over_f))
            chosen_funcs = (
                []
                if not max_funcs or curr_cls.is_interface()
                else ut.random.sample(overridable_funcs, k=k)
            )
            for f in chosen_funcs:
                funcs.append(
                    self._gen_func_from_existing(f,
                                                 super_cls_info.type_var_map,
                                                 curr_cls.is_final,
                                                 curr_cls.is_interface()))
            max_funcs = max_funcs - len(chosen_funcs)
            if max_funcs < 0:
                return funcs
            for _ in range(ut.random.integer(0, max_funcs)):
                funcs.append(
                    self.gen_func_decl(not_void=not_void,
                                       class_is_final=curr_cls.is_final,
                                       abstract=abstract,
                                       is_interface=curr_cls.is_interface()))
        return funcs

    # And

    def _gen_func_from_existing(self,
                                func: ast.FunctionDeclaration,
                                type_var_map: tu.TypeVarMap,
                                class_is_final: bool,
                                is_interface: bool) -> ast.FunctionDeclaration:
        """Generate a method that overrides an existing method.

        Args:
            func: Method to override.
            type_var_map: TypeVarMap of func
            class_is_final: is current class final.
            is_interface: is current class an interface.

        Returns:
            A function declaration.
        """
        params = deepcopy(func.params)
        type_params, substituted_type_params = \
            self._gen_type_params_from_existing(func, type_var_map)
        type_param_names = [t.name for t in type_params]
        ret_type = func.ret_type
        inherits_param_with_default = func.inherits_param_with_default
        assert func.visibility.resolve() != ast.Visibilities.PRIVATE
        for p in params:
            if p.default is not None:
                inherits_param_with_default = True
            sub = False
            sub_type_map = {
                k: v for k, v in type_var_map.items()
                if k.name not in type_param_names
            }
            old = p.get_type()
            p.param_type = tp.substitute_type(p.get_type(), sub_type_map)
            sub = old != p.get_type()
            if not sub:
                p.param_type = tp.substitute_type(p.get_type(),
                                                  substituted_type_params)
            p.default = None
        sub = False
        sub_type_map = {
            k: v for k, v in type_var_map.items()
            if k.name not in type_param_names
        }
        old = ret_type
        ret_type = tp.substitute_type(ret_type, sub_type_map)
        sub = old != ret_type
        if not sub:
            ret_type = tp.substitute_type(ret_type, substituted_type_params)
        new_func = self.gen_func_decl(func_name=func.name, etype=ret_type,
                                      not_void=False,
                                      class_is_final=class_is_final,
                                      params=params,
                                      is_interface=is_interface,
                                      declared_as_override=True,
                                      inherits_param_with_default=inherits_param_with_default,
                                      type_params=type_params)
        return new_func

    # Where

    def _gen_type_params_from_existing(self,
                                       func: ast.FunctionDeclaration,
                                       type_var_map: tu.TypeVarMap
                                       ) -> tuple[list[tp.TypeParameter], tu.TypeVarMap]:
        """Gen type parameters for a function that overrides a parameterized
            function.

        Args:
            func: Function to override.
            type_var_map: TypeVarMap of func.

        Returns:
            A list of available type parameters, and TypeVarMap for the type
            parameters of func
        """
        if not func.type_parameters:
            return [], {}
        substituted_type_params = {}
        curr_type_vars = self._get_type_variable_names()
        func_type_vars = [t.name for t in func.type_parameters]
        class_type_vars = [t for t in curr_type_vars
                           if t not in func_type_vars]
        blacklist = func_type_vars + curr_type_vars + list(type_var_map.keys())
        new_type_params = []
        for t_param in func.type_parameters:
            # Here, we substitute the bound of an overridden parameterized
            # function based on the type arguments of the superclass.
            new_type_param = deepcopy(t_param)
            if t_param.name in curr_type_vars:
                # The child class contains a type variable that has the
                # same name with a type variable of the overridden function.
                # So we change the name of the function's type variable to
                # avoid the conflict.
                new_name = ut.random.caps(blacklist=blacklist)
                func_type_vars.append(new_name)
                blacklist.append(new_name)
                new_type_param.name = new_name
                substituted_type_params[t_param] = new_type_param

            if new_type_param.bound is not None:
                sub = False
                sub_type_map = {
                    k: v for k, v in type_var_map.items()
                    if k.name not in func_type_vars \
                       or k.name not in class_type_vars
                }
                old = new_type_param.bound
                bound = tp.substitute_type(new_type_param.bound,
                                           sub_type_map)
                sub = old != bound

                if not sub:
                    bound = tp.substitute_type(bound, substituted_type_params)
                new_type_param.bound = bound
            new_type_params.append(new_type_param)
        return new_type_params, substituted_type_params

    def gen_field_decl(self, etype: tp.Type | None = None,
                       class_is_final: bool = True,
                       add_to_parent: bool = True,
                       declared_as_override: bool = False,
                       visibility: ast.Visibility | None = None) -> ast.FieldDeclaration:
        """Generate a class Field Declaration.

        Args:
            etype: Field type.
            class_is_final: Is the class final.
            add_to_parent: Add the field to the parent namespace.
            declared_as_override: Whether the field is declared as an override.
            visibility: Explicily declared visibility.
        """
        name = self._gen_name('lower')

        if visibility is None:
            weights = [
                cfg.prob.property_visibility.public,
                cfg.prob.property_visibility.private if not declared_as_override else 0,
                cfg.prob.property_visibility.not_specified,
            ]
            # If no allowed visibility has weight, leave it unspecified.
            visibility = ast.Visibilities.UNKNOWN
            if any(weights):
                visibility = ut.random.r.choices(
                    population=[
                        ast.Visibilities.PUBLIC,
                        ast.Visibilities.PRIVATE,
                        ast.Visibilities.UNKNOWN,
                    ],
                    weights=weights,
                )[0]

        is_locally_open = (
                visibility.resolve() != ast.Visibilities.PRIVATE and

                (
                    # In Kotlin all override fields are open, unless final is written
                        (declared_as_override and ut.random.bool(1 - cfg.prob.class_fields_modality.override_final)) or
                        # In Kotlin all ordinary fields are final, unless open is written
                        (not declared_as_override and ut.random.bool(
                            1 - cfg.prob.class_fields_modality.declaration_final))
                )
        )

        is_immutable = ut.random.bool(cfg.prob.class_field_is_immutable)
        field_type = etype or self.select_type(exclude_contravariants=True,
                                               exclude_covariants=not is_immutable)
        field = ast.FieldDeclaration(name, field_type, is_immutable=is_immutable, visibility=visibility,
                                     can_override=is_locally_open)
        if add_to_parent:
            self._add_node_to_parent(self.namespace, field)
        return field

    def gen_variable_decl(self,
                          etype: tp.Type | None = None,
                          only_leaves: bool = False,
                          expr: ast.Expr | None = None) -> ast.VariableDeclaration:
        """Generate a Variable Declaration.

        Args:
            etype: the type of the variable.
            only_leaves: do not generate new leaves except from `expr`.
            expr: an expression to assign to the variable.

        Returns:
            A Variable Declaration
        """
        var_type = etype if etype else self.select_type()
        initial_depth = self.depth
        self.depth += 1
        # NOTE maybe we should disable sam coercion for Kotlin
        # the following code does not compile
        # fun interface FI { fun foo(p: Int): Long }
        # var v: FI = {x: Int -> x.toLong()}
        expr = expr or self.generate_expr(var_type, only_leaves,
                                          sam_coercion=True)
        self.depth = initial_depth
        is_final = ut.random.bool()
        # We cannot set ? extends X as the type of a variable.
        vtype = var_type.get_bound_rec() if var_type.is_wildcard() else \
            var_type
        var_decl = ast.VariableDeclaration(
            self._gen_name('lower'),
            expr=expr,
            is_final=is_final,
            var_type=vtype,
            inferred_type=var_type)
        self._add_node_to_parent(self.namespace, var_decl)
        return var_decl

    ##### Expressions #####

    def _get_class_attributes(self, class_decl: ast.ClassDeclaration,
                              attr_name: str) -> list[gu.AttributeDeclaration]:
        class_decls = self.context.get_classes(self.namespace).values()
        attributes = []
        if attr_name == 'functions':
            attributes = class_decl.get_callable_functions(class_decls)
        else:
            attributes = class_decl.get_all_fields(class_decls)
        return [attr
                for attr in attributes
                if getattr(attr, 'visibility').resolve() != ast.Visibilities.PRIVATE]

    ## PUBLIC API CHECKERS ##
    def _call_site_visibility_allowed_by_public_api_inline_checkers(
            self, decl: ast.Declaration) -> bool:
        if self.context.has_call_context(PublicApiInlineBody):
            if not getattr(decl, 'visibility', ast.Visibilities.PUBLIC).resolve().is_public_api:
                return False
        return True

    ## INLINE CYCLE CHECKERS ##
    def _current_inline_source(self) -> tuple[
            ast.FunctionDeclaration, str | IrFunctionBodyStub
    ] | None:
        """Return the nearest enclosing inline call node (func, location), if any.
        """
        source = self.context.current_call_context(InliningSource)
        return source.node if source is not None else None

    def _requires_inline_edge(self, callee: ast.FunctionDeclaration) -> bool:
        return (
                self._current_inline_source() is not None and
                isinstance(callee, ast.FunctionDeclaration) and
                callee.is_inline
        )

    def _inline_edge_allowed(self, callee: ast.FunctionDeclaration,
                             target_param_name: str | None = None) -> bool:
        if not self._requires_inline_edge(callee):
            return True
        source = self._current_inline_source()
        assert source is not None
        source_func = source[0]
        # RECURSION_IN_INLINE (Frontend)
        if source_func is callee:
            return False
        target_location = target_param_name if target_param_name is not None else IrFunctionBodyStub()
        target = (callee, target_location)
        return self.inline_call_graph.can_add_edge(source, target)

    def _record_inline_edge(self, callee: ast.FunctionDeclaration,
                            target_param_name: str | None = None) -> None:
        if not self._requires_inline_edge(callee):
            return
        source = self._current_inline_source()
        assert source is not None
        target_location = target_param_name if target_param_name is not None else IrFunctionBodyStub()
        target = (callee, target_location)
        assert self.inline_call_graph.add_edge(source, target)

    ## CHECKERS FROM EXTENDING GENERATION CAPABILITIES ##
    # TODO: Lambdas must be considered separately, they have complex interactions with local context
    def _var_decls_allowed(self) -> bool:
        """Whether new variable declarations may be created here.

        Prohibits creation of variable declaration hoists in default value expressions
        """
        return not self.context.has_call_context(DefaultValueGeneration)

    ## CHECKERS FOR SUPPORTING CROSSMODULE ##

    def _allowed_by_explicit_imports_only_in_generation_paths_checker(
            self, decl: ast.Declaration) -> bool:
        """Is this declaration directly imported vs obtained from transitive closure

        Context always has full transitive closure, but since we want to test direct imports
        we'll only use directly imported declarations for fresh code generation paths.
        """
        if self.target_module is None:
            return True
        name = str(decl.name)
        module, separator, _ = name.rpartition('.')
        if not separator:
            return True
        if (module != self.target_module and
                module not in self._direct_dependency_modules):
            return False
        return self.context.get_decl(ast.GLOBAL_NAMESPACE, name) is decl

    # This function respects call sites, and when generate_expr tries to redo generation on failure, it doesn't add new ExprCallSites
    def generate_expr(self,
                      expr_type: tp.Type | None = None,
                      only_leaves: bool = False,
                      subtype: bool = True,
                      exclude_var: bool = False,
                      gen_bottom: bool = False,
                      sam_coercion: bool = False) -> ast.Expr:
        """Generate an expression.

        This function could produce new nodes external to the generated
        expression as a side effect. For instance, it could generate new
        variable declarations.

        Args:
            expr_type: The type that the expression should have.
            only_leaves: do not generate new leaves except from `expr`.
            subtype: The type of the generated expression could be a subtype
                of `expr_type`.
            exclude_var: if this option is false, then it could assign the
                generated expression into a variable, and return that
                variable reference.
            gen_bottom: Generate a bottom constant.
            sam_coercion: Enable sam coercion.

        Returns:
            The generated expression.
        """

        self.context.push_call_context(ExprCallSite())
        try:
            expr = self._generate_expr(expr_type=expr_type,
                                       only_leaves=only_leaves,
                                       subtype=subtype,
                                       exclude_var=exclude_var,
                                       gen_bottom=gen_bottom,
                                       sam_coercion=sam_coercion)
        finally:
            self.context.pop_call_context()

        return expr

    def _generate_expr(self,
                       expr_type: tp.Type | None = None,
                       only_leaves: bool = False,
                       subtype: bool = True,
                       exclude_var: bool = False,
                       gen_bottom: bool = False,
                       sam_coercion: bool = False) -> ast.Expr:
        """Generate an expression.

        This function could produce new nodes external to the generated
        expression as a side effect. For instance, it could generate new
        variable declarations.

        Args:
            expr_type: The type that the expression should have.
            only_leaves: do not generate new leaves except from `expr`.
            subtype: The type of the generated expression could be a subtype
                of `expr_type`.
            exclude_var: if this option is false, then it could assign the
                generated expression into a variable, and return that
                variable reference.
            gen_bottom: Generate a bottom constant.
            sam_coercion: Enable sam coercion.

        Returns:
            The generated expression.
        """
        if gen_bottom:
            return ast.BottomConstant(None)
        find_subtype = (
                expr_type and
                subtype and expr_type != self.bt_factory.get_void_type()
                and ut.random.bool()
        )
        expr_type = expr_type or self.select_type()
        if find_subtype:
            subtypes = tu.find_subtypes(expr_type, self.get_types(),
                                        include_self=True, concrete_only=True)
            old_type = expr_type
            expr_type = ut.random.choice(subtypes)
            msg = "Found subtype of {}: {}".format(old_type, expr_type)
            log(self.logger, msg)
        generators = self.get_generators(expr_type, only_leaves, subtype,
                                         exclude_var, sam_coercion=sam_coercion)
        expr = ut.random.choice(generators)(expr_type)
        # Make a probabilistic choice, and assign the generated expr
        # into a variable, and return that variable reference.
        gen_var = (
                not only_leaves and
                self._var_decls_allowed() and
                expr_type != self.bt_factory.get_void_type() and
                self._vars_in_context[self.namespace] < cfg.limits.max_var_decls and
                ut.random.bool()
        )
        if gen_var:
            self._vars_in_context[self.namespace] += 1
            var_decl = self.gen_variable_decl(expr_type, only_leaves,
                                              expr=expr)
            expr = ast.Variable(var_decl.name)
        return expr

    # pylint: disable=unused-argument
    def gen_assignment(self,
                       expr_type: tp.Type,
                       only_leaves: bool = False,
                       subtype: bool = True) -> ast.Assignment:
        """Generate an assignment expressions.

        Args:
            expr_type: The value that the assignment expression should hold.
            only_leaves: do not generate new leaves except from `expr`.
            subtype: The type of the generated expression could be a subtype
                of `expr_type`.
        """
        # Get all non-final variables for performing the assignment.
        variables = self._get_assignable_vars()
        initial_depth = self.depth
        self.depth += 1
        if not variables:
            # Ok, it's time to find a class with non-final fields,
            # generate an object of this class, and perform the assignment.
            res = self._get_classes_with_assignable_fields()
            if res:
                expr_type, field = res
                variables = [(self.generate_expr(expr_type,
                                                 only_leaves, subtype), field)]
        if not variables:
            # Nothing of the above worked, so generate a 'var' variable,
            # and perform the assignment
            etype = self.select_type(exclude_covariants=True,
                                     exclude_contravariants=True)
            self._vars_in_context[self.namespace] += 1
            # If there are not variable declarations that match our criteria,
            # we have to create a new variable declaration.
            var_decl = self.gen_variable_decl(etype, only_leaves)
            var_decl.is_final = False
            var_decl.var_type = var_decl.get_type()
            self.depth = initial_depth
            return ast.Assignment(var_decl.name,
                                  self.generate_expr(var_decl.get_type(),
                                                     only_leaves, subtype))
        receiver, variable = ut.random.choice(variables)
        self.depth = initial_depth
        gen_bottom = (
                variable.get_type().is_wildcard() or
                (
                        variable.get_type().is_parameterized() and
                        variable.get_type().has_wildcards()
                )
        )
        return ast.Assignment(variable.name, self.generate_expr(
            variable.get_type(), only_leaves, subtype, gen_bottom=gen_bottom),
                              receiver=receiver)

    # Where

    def _get_assignable_vars(
            self) -> list[tuple[ast.Expr | None,
                                ast.VariableDeclaration | ast.FieldDeclaration]]:
        """Get all non-final variables in context.

        Note that variables inside lambdas in Java should be either final, or
        effectively final.
        """
        variables = []
        for var in self.context.get_vars(self.namespace).values():
            if self._inside_java_lambda:
                continue

            if not self._allowed_by_explicit_imports_only_in_generation_paths_checker(var):
                continue

            if not self._call_site_visibility_allowed_by_public_api_inline_checkers(var):
                continue

            # TODO: Keep before we refactor VariableDeclaration to also disentangle is_immutable from is_final
            # as a part of making it Kotlin specific
            if isinstance(var, ast.VariableDeclaration):
                if not var.is_final:
                    variables.append((None, var))
                    continue
            elif isinstance(var, ast.FieldDeclaration):
                if not var.is_immutable:
                    variables.append((None, var))
                    continue
            var_type = self._get_var_type_to_search(var.get_type())
            if not var_type:
                continue
            if isinstance(getattr(var_type, 't_constructor', None),
                          self.function_type):
                continue
            cls, type_var_map = self._get_class(var_type)
            for field in cls.fields:
                # Ok here we create a new field whose type corresponds
                # to the type argument with which the class 'c' is
                # instantiated.
                field_sub = ast.FieldDeclaration(
                    field.name,
                    field_type=tp.substitute_type(field.get_type(),
                                                  type_var_map)
                )
                # TODO: Pass context to resolve, as we consider FirStatusResolver to solve EffectiveVisibiliy as well
                if not field.is_immutable and field.visibility.resolve() != ast.Visibilities.PRIVATE:
                    variables.append((ast.Variable(var.name), field_sub))
        return variables

    # And

    def _get_classes_with_assignable_fields(
            self) -> tuple[tp.Type, ast.FieldDeclaration] | None:
        """Get classes with non-final fields.

        Returns:
            A list that contains tuples of expressions that produce objects
            of a class, and field declarations.
        """
        classes = []
        class_decls = self.context.get_classes(self.namespace).values()
        for c in class_decls:
            if not self._allowed_by_explicit_imports_only_in_generation_paths_checker(c):
                continue
            for field in c.fields:
                if not field.is_immutable and field.visibility.resolve() != ast.Visibilities.PRIVATE:
                    classes.append((c, field))
        assignable_types = []
        for c, f in classes:
            t, type_var_map = c.get_type(), {}
            if t.is_type_constructor():
                variance_choices = {
                    t_param: (False, True)
                    for t_param in t.type_parameters
                }
                t, type_var_map = tu.instantiate_type_constructor(
                    t, self.get_types(exclude_arrays=True),
                    variance_choices=variance_choices,
                    disable_variance_functions=self.disable_variance_functions,
                    enable_pecs=self.enable_pecs
                )
                # Ok here we create a new field whose type corresponds
                # to the type argument with which the class 'c' is
                # instantiated.
                f = ast.FieldDeclaration(
                    f.name,
                    field_type=tp.substitute_type(f.get_type(),
                                                  type_var_map)
                )
            assignable_types.append((t, f))

        if not assignable_types:
            return None
        return ut.random.choice(assignable_types)

    def gen_field_access(self,
                         etype: tp.Type,
                         only_leaves: bool = False,
                         subtype: bool = True) -> ast.FieldAccess:
        """Generate a field access expression.

        Args:
            expr_type: The value that the field access should return.
            only_leaves: do not generate new leaves except from `expr`.
            subtype: The type of the generated expression could be a subtype
                of `expr_type`.
        """
        initial_depth = self.depth
        self.depth += 1
        objs = self._get_matching_objects(etype, subtype, 'fields')
        if not objs:
            type_f = self._get_matching_class(etype, subtype=subtype,
                                              attr_name='fields')
            if type_f is None:
                type_f = self._gen_matching_class(
                    etype, 'fields', not_void=True,
                )
            receiver = self.generate_expr(type_f.receiver_t, only_leaves)
            objs.append(gu.AttrReceiverInfo(
                receiver, None, type_f.attr_decl, None))
        objs = [(obj.receiver_expr, obj.attr_decl) for obj in objs]
        receiver, attr = ut.random.choice(objs)
        self.depth = initial_depth
        return ast.FieldAccess(receiver, attr.name)

    def gen_variable(self,
                     etype: tp.Type,
                     only_leaves: bool = False,
                     subtype: bool = True) -> ast.Variable:
        """Generate a variable.

        First, it searches for all variables in the scope. In case it doesn't
        find any variable of etype, then it generates one.

        Args:
            expr_type: The type that the variable should have.
            only_leaves: do not generate new leaves except from `expr`.
            subtype: The type of the generated variable could be a subtype
                of `expr_type`.
        """
        # Get all variables declared in the current namespace or
        # the outer namespace.
        variables = self.context.get_vars(self.namespace).values()
        # Case where we want only final variables
        # Or variables declared in the nested function
        if self._inside_java_lambda:
            variables = list(filter(
                lambda v: (getattr(v, 'is_final', False) or v not in
                           self.context.get_vars(self.namespace[:-1]).values()),
                variables))
        variables = [
            v for v in variables
            if self._call_site_visibility_allowed_by_public_api_inline_checkers(v)
               and self._allowed_by_explicit_imports_only_in_generation_paths_checker(v)
        ]
        # If we need to use a variable of a specific types, then filter
        # all variables that match this specific type.
        if subtype:
            fun = lambda v, t: v.get_type().is_assignable(t)
        else:
            fun = lambda v, t: v.get_type() == t
        variables = [v for v in variables if fun(v, etype)]
        if not variables:
            # Internal retries don't change ExprCallSite
            return self._generate_expr(etype, only_leaves=only_leaves,
                                       subtype=subtype, exclude_var=True)
        # We want to access it first, before returning the name
        varia = ut.random.choice(variables)
        if isinstance(varia, ast.ParameterDeclaration) and varia.inlining_scope == ast.InliningScope.INLINE:
            valid_usage_of_inline_param = False
            debug_param_str = ""

            if self.context.call_context_stack_suffix_types(FunctionCallParamGeneration, ExprCallSite):
                # Direct call from FunctionCallParamGeneration
                # TODO: is there a better way?
                assert isinstance(self.context._subtree_call_stack[-2], FunctionCallParamGeneration)
                debug_param_str = "(param) " + self.context._subtree_call_stack[-2].target_param.inlining_scope.name + " " + str(self.context._subtree_call_stack[-2].target_param.get_type())
                if self.context._subtree_call_stack[-2].target_param.inlining_scope == ast.InliningScope.INLINE:
                    # The only case, where inline parameter can be returned by ast.Variable(...) without needing to change to noinline
                    valid_usage_of_inline_param = True

            if not valid_usage_of_inline_param:
                # Escalate inline param to prevent compiler error
                if self.record_escalations:
                    self._record_escalation(
                        call_stack_semantic=self.context.call_context_tail(2),
                        call_stack_debugger=call_stack_tail(6),
                        escalated_param_inlining_scope=None if not debug_param_str else self.context._subtree_call_stack[-2].target_param.inlining_scope.name,
                        escalated_details=None if not debug_param_str else str(self.context._subtree_call_stack[-2].target_param.get_type())
                    )
                self._escalate_inline_param(param=varia)
        return ast.Variable(varia.name)

    def gen_array_expr(self,
                       expr_type: tp.Type,
                       only_leaves: bool = False,
                       subtype: bool = True) -> ast.ArrayExpr:
        """Generate an array expression

        Args:
            expr_type: The type of the array
            only_leaves: do not generate new leaves except from `expr`.
            subtype: The type of the generated array could be a subtype
                of `expr_type`.
        """
        arr_len = ut.random.integer(0, 3)
        etype = expr_type.type_args[0]
        exprs = [
            self.generate_expr(etype, only_leaves=only_leaves, subtype=subtype)
            for _ in range(arr_len)
        ]
        # An array expression (i.e., emptyArray<T>(), arrayOf<T>) cannot
        # take wildcards.
        return ast.ArrayExpr(expr_type.to_variance_free(), arr_len, exprs)

    # pylint: disable=unused-argument
    def gen_equality_expr(self,
                          expr_type: tp.Type,
                          only_leaves: bool = False) -> ast.EqualityExpr:
        """Generate an equality expression

        It generates two additional expression for performing the comparison
        between them.

        Args:
            expr_type: exists for compatibility reasons.
            only_leaves: do not generate new leaves except from `expr`.
        """
        initial_depth = self.depth
        self.depth += 1
        exclude_function_types = self.language == 'java'
        etype = self.select_type(exclude_function_types=exclude_function_types)
        op = ut.random.choice(ast.EqualityExpr.VALID_OPERATORS[self.language])
        # Operands have no expected type.
        e1 = self._without_generic_func_refs(
            self.generate_expr(etype, only_leaves, subtype=False), only_leaves)
        e2 = self._without_generic_func_refs(
            self.generate_expr(etype, only_leaves, subtype=False), only_leaves)
        self.depth = initial_depth
        return ast.EqualityExpr(e1, e2, op)

    # pylint: disable=unused-argument
    def gen_logical_expr(self,
                         expr_type: tp.Type,
                         only_leaves: bool = False) -> ast.LogicalExpr:
        """Generate a logical expression

        It generates two additional expression for the logical expression.

        Args:
            expr_type: exists for compatibility reasons.
            only_leaves: do not generate new leaves except from `expr`.
        """
        initial_depth = self.depth
        self.depth += 1
        op = ut.random.choice(ast.LogicalExpr.VALID_OPERATORS[self.language])
        e1 = self.generate_expr(self.bt_factory.get_boolean_type(),
                                only_leaves)
        e2 = self.generate_expr(self.bt_factory.get_boolean_type(),
                                only_leaves)
        self.depth = initial_depth
        return ast.LogicalExpr(e1, e2, op)

    # pylint: disable=unused-argument
    def gen_comparison_expr(self,
                            expr_type: tp.Type,
                            only_leaves: bool = False
                            ) -> ast.ComparisonExpr | ast.EqualityExpr:
        """Generate a comparison expression

        It generates two additional expression for performing the comparison
        between them.
        It supports only built-in types.

        Args:
            expr_type: exists for compatibility reasons.
            only_leaves: do not generate new leaves except from `expr`.
        """
        valid_types = [
            self.bt_factory.get_string_type(),
            self.bt_factory.get_boolean_type(),
            self.bt_factory.get_double_type(),
            self.bt_factory.get_char_type(),
            self.bt_factory.get_float_type(),
            self.bt_factory.get_integer_type(),
            self.bt_factory.get_byte_type(),
            self.bt_factory.get_short_type(),
            self.bt_factory.get_long_type(),
            self.bt_factory.get_big_decimal_type(),
            self.bt_factory.get_big_integer_type(),
        ]
        number_types = self.bt_factory.get_number_types()
        e2_types = {
            self.bt_factory.get_string_type(): [
                self.bt_factory.get_string_type()
            ],
            self.bt_factory.get_boolean_type(): [
                self.bt_factory.get_boolean_type()
            ],
            self.bt_factory.get_double_type(): number_types,
            self.bt_factory.get_big_decimal_type(): number_types,
            self.bt_factory.get_char_type(): [
                self.bt_factory.get_char_type()
            ],
            self.bt_factory.get_float_type(): number_types,
            self.bt_factory.get_integer_type(): number_types,
            self.bt_factory.get_big_integer_type(): number_types,
            self.bt_factory.get_byte_type(): number_types,
            self.bt_factory.get_short_type(): number_types,
            self.bt_factory.get_long_type(): number_types
        }
        initial_depth = self.depth
        self.depth += 1
        op = ut.random.choice(
            ast.ComparisonExpr.VALID_OPERATORS[self.language])
        e1_type = ut.random.choice(valid_types)
        e2_type = ut.random.choice(e2_types[e1_type])
        e1 = self.generate_expr(e1_type, only_leaves)
        e2 = self.generate_expr(e2_type, only_leaves)
        self.depth = initial_depth
        if self.language == 'java' and e1_type.name in ('Boolean', 'String'):
            op = ut.random.choice(
                ast.EqualityExpr.VALID_OPERATORS[self.language])
            return ast.EqualityExpr(e1, e2, op)
        return ast.ComparisonExpr(e1, e2, op)

    def gen_conditional(self,
                        etype: tp.Type,
                        only_leaves: bool = False,
                        subtype: bool = True) -> ast.Conditional:
        """Generate a conditional expression.

        It generates 3 sub expressions, one for each branch, and one for
        the conditional.

        Args:
            etype: type for each sub expression.
            only_leaves: do not generate new leaves except from `expr`.
            subtype: The type of the sub expressions could be a subtype of
                `etype`.
        """
        initial_depth = self.depth
        self.depth += 3
        cond = self.generate_expr(self.bt_factory.get_boolean_type(),
                                  only_leaves)

        if subtype:
            subtypes = tu.find_subtypes(etype, self.get_types(),
                                        include_self=True, concrete_only=True)
            true_type = ut.random.choice(subtypes)
            false_type = ut.random.choice(subtypes)
            tmp_t = ut.random.choice(subtypes)
            # Find which of the given types is the supertype.
            cond_type = functools.reduce(
                lambda acc, x: acc if x.is_subtype(acc) else x,
                [true_type, false_type],
                tmp_t
            )
        else:
            true_type, false_type, cond_type = etype, etype, etype
        true_expr = self.generate_expr(true_type, only_leaves, subtype=False)
        false_expr = self.generate_expr(false_type, only_leaves, subtype=False)
        self.depth = initial_depth

        # Note that this an approximation of the type of the whole conditional.
        # To properly estimate the type of conditional, we need to implement
        # the LUB algorithm.
        # Note the type passed in conditional may be imprecise in the following
        # scenario:
        # class A
        # class B extends A
        # class C extends B
        # class D extends B
        #
        # gen_conditional with type A
        # true branch type C
        # false branch type D
        #
        # The type will assign to the conditional will be A, but the correct
        # one is B.
        return ast.Conditional(cond, true_expr, false_expr, cond_type)

    def gen_is_expr(self,
                    expr_type: tp.Type,
                    only_leaves: bool = False,
                    subtype: bool = True) -> ast.Conditional:
        """Generate an is expression.

        If it cannot detect a subtype for the expr_type, then it just generates
        a new expression of expr_type.

        Args:
            expr_type: type to smart cast.
            only_leaves: do not generate new leaves except from `expr`.
            subtype: The type of the sub expressions could be a subtype of
                `expr_type`.

        Returns:
            A conditional with is.
        """

        def _get_extra_decls(namespace: NamespacePath) -> list[ast.Declaration]:
            return [
                v
                for v in self.context.get_declarations(
                    namespace, only_current=True).values()
                if (isinstance(v, (ast.VariableDeclaration,
                                   ast.FunctionDeclaration)))
            ]

        final_vars = [
            v
            for v in self.context.get_vars(self.namespace).values()
            if (
                    self._allowed_by_explicit_imports_only_in_generation_paths_checker(v) and
                    # We can smart cast local variables that are final, have
                    # explicit types, and are not overridable.
                    # Inline param is never here, as it is ast.ParameterDeclaration
                    isinstance(v, ast.VariableDeclaration) and
                    getattr(v, 'is_final', True) and
                    not v.is_type_inferred and
                    not getattr(v, 'can_override', True)
            )
        ]
        if not final_vars:
            # Internal retries don't change ExprCallSite
            return self._generate_expr(expr_type, only_leaves=True,
                                       subtype=subtype)
        prev_depth = self.depth
        self.depth += 3
        var = ut.random.choice(final_vars)
        var_type = var.get_type()
        subtypes = tu.find_subtypes(var_type, self.get_types(),
                                    include_self=False, concrete_only=True)
        subtypes = self._filter_subtypes(subtypes, var_type)
        if not subtypes:
            # Internal retries don't change ExprCallSite
            return self._generate_expr(expr_type, only_leaves=True,
                                       subtype=subtype)

        subtype = ut.random.choice(subtypes)
        initial_decls = _get_extra_decls(self.namespace)
        prev_namespace = self.namespace
        self.namespace += ('true_block',)
        # Here, we create a 'virtual' variable declaration inside the
        # namespace of the block corresponding to the true branch. This
        # variable has the same name with the variable that appears in
        # the left-hand side of the 'is' expression, but its type is the
        # selected subtype.
        self.context.add_var(self.namespace, var.name,
                             ast.VariableDeclaration(
                                 var.name,
                                 ast.BottomConstant(var.get_type()),
                                 var_type=subtype))
        true_expr = self.generate_expr(expr_type)
        # We pop the variable from context. Because it's no longer used.
        self.context.remove_var(self.namespace, var.name)
        extra_decls_true = [v for v in _get_extra_decls(self.namespace)
                            if v not in initial_decls]
        if extra_decls_true:
            true_expr = ast.Block(extra_decls_true + [true_expr],
                                  is_func_block=False)
        self.namespace = prev_namespace + ('false_block',)
        false_expr = self.generate_expr(expr_type, only_leaves=only_leaves,
                                        subtype=subtype)
        extra_decls_false = [v for v in _get_extra_decls(self.namespace)
                             if v not in initial_decls]
        if extra_decls_false:
            false_expr = ast.Block(extra_decls_false + [false_expr],
                                   is_func_block=False)
        self.namespace = prev_namespace
        self.depth = prev_depth
        return ast.Conditional(
            ast.Is(ast.Variable(var.name), subtype),
            true_expr,
            false_expr,
            expr_type
        )

    # Where

    def _filter_subtypes(self, subtypes: list[tp.Type],
                         initial_type: tp.Type) -> list[tp.Type]:
        """Filter out types that cannot be smart casted.

        The types that cannot be smart casted are Type Variables and
        Parameterized Types. The only exception is Kotlin in which we can
        smart cast parameterized types.
        """
        new_subtypes = []
        for t in subtypes:
            if t.is_type_var():
                continue
            if self.language != 'kotlin':
                # We can't check the instance of a parameterized type due
                # to type erasure. The only exception is Kotlin, see below.
                if not t.is_parameterized():
                    new_subtypes.append(t)
                continue

            # In Kotlin, you can smart cast a parameterized type like the
            # following.

            # class A<T>
            # class B<T> extends A<T>
            # fun test(x: A<String>) {
            #   if (x is B) {
            #      // the type of x is B<String> here.
            #   }
            # }
            if t.is_parameterized():
                t_con = t.t_constructor
                if t_con.is_subtype(initial_type):
                    continue
            new_subtypes.append(t)
        return new_subtypes

    def gen_lambda(self,
                   etype: tp.Type | None = None,
                   not_void: bool = False,
                   params: list[ast.ParameterDeclaration] | None = None,
                   only_leaves: bool = False
                   ) -> ast.Lambda:
        """Generate a lambda expression.

        Lambdas have shadow names that we can use them in the context to
        retrieve them.

        Args:
            etype: return type of the lambda.
            not_void: the lambda should not return void.
            shadow_name: give a specific shadow name.
            params: parameters for the lambda.
        """
        if self.declaration_namespace:
            namespace = self.declaration_namespace
        else:
            namespace = self.namespace

        initial_namespace = self.namespace
        shadow_name = "lambda_" + str(next(self.int_stream))
        self.namespace += (shadow_name,)
        initial_depth = self.depth
        self.depth += 1

        prev_inside_java_lamdba = self._inside_java_lambda
        self._inside_java_lambda = self.language == "java"

        params = params if params is not None else self._gen_func_params()
        param_types = [p.param_type for p in params]
        for p in params:
            self.context.add_var(self.namespace, p.name, p)
        ret_type = self._get_func_ret_type(params, etype, not_void=not_void)
        signature = tp.ParameterizedType(
            self.bt_factory.get_function_type(len(params)),
            param_types + [ret_type])
        res = ast.Lambda(shadow_name, params, ret_type, None, signature)
        self.context.add_lambda(initial_namespace, shadow_name, res)
        body = self._gen_func_body(ret_type)
        res.body = body

        self.depth = initial_depth
        self.namespace = initial_namespace
        self._inside_java_lambda = prev_inside_java_lamdba

        return res

    def gen_func_call(self,
                      etype: tp.Type,
                      only_leaves: bool = False,
                      subtype: bool = True) -> ast.FunctionCall:
        """Generate a function call.

        The function call could be either a normal function call, or a function
        call from a function reference.
        Note that this function may generate a new function/class as a side
        effect.

        Args:
            etype: the type that the function call should return.
            only_leaves: do not generate new leaves except from `expr`.
            subtype: The returned type could be a subtype of `etype`.

        Returns:
            A function call.
        """
        if ut.random.bool(cfg.prob.func_ref_call):
            ref_call = self._gen_func_call_ref(etype, only_leaves, subtype)
            if ref_call:
                return ref_call
            # NOTE we could use _gen_func_call to generate function references
            # for producing function calls, but then we should always cast them.
        return self._gen_func_call(etype, only_leaves, subtype)

    # gen_func_call Where

    @staticmethod
    def _reified_args_are_valid(info: gu.AttrAccessInfo) -> bool:
        """Whether a matched callee passes reifiable type arguments to its
        reified type parameters."""
        if not isinstance(info.attr_decl, ast.FunctionDeclaration):
            return True
        return tu.reified_args_are_valid(
            info.attr_decl.type_parameters,
            {**(info.receiver_inst or {}), **(info.attr_inst or {})})

    def _gen_func_call(self,
                       etype: tp.Type,
                       only_leaves: bool = False,
                       subtype: bool = True) -> ast.FunctionCall:
        """Generate a function call.

        Args:
            etype: the type that the function call should return.
            only_leaves: do not generate new leaves except from `expr`.
            subtype: The returned type could be a subtype of `etype`.
        """
        log(self.logger, "Generating function call of type {}".format(etype))
        funcs = self._get_matching_function_declarations(etype, subtype)
        if not funcs:
            msg = "No compatible functions in the current scope for type {}"
            log(self.logger, msg.format(etype))
            type_fun = self._get_matching_class(etype, subtype=subtype,
                                                attr_name='functions')
            if type_fun is not None and not self._reified_args_are_valid(type_fun):
                type_fun = None
            if type_fun is None:
                msg = "No compatible classes for type {}"
                log(self.logger, msg.format(etype))
                # Here, we generate a function or a class containing a function
                # whose return type is 'etype'.  Its reified type parameters
                # get reifiable type arguments: `gen_type_params` gives them
                # only bounds that some reifiable type satisfies.
                type_fun = self._gen_matching_func(etype, not_void=True)
            receiver = self._gen_fresh_receiver(type_fun, only_leaves)
            funcs.append(gu.AttrReceiverInfo(receiver, type_fun.receiver_inst,
                                             type_fun.attr_decl, type_fun.attr_inst))

        in_inline_body = getattr(
            self.context.current_call_context(FunctionBodyGeneration),
            "is_inline",
            False,
        )
        if in_inline_body:
            inline_funcs = list(filter(
                lambda candidate: candidate.attr_decl.is_inline,
                funcs
            ))
            if inline_funcs and ut.random.bool(cfg.prob.inline_chains):
                funcs = inline_funcs

        rand_func = ut.random.choice(funcs)
        func = rand_func.attr_decl
        self._record_inline_edge(func)
        receiver = rand_func.receiver_expr
        params_map = rand_func.receiver_inst
        func_type_map = rand_func.attr_inst

        params_map.update(func_type_map or {})

        msg = ("Selected callee method {}: type {}; receiver {}; "
               "TypeVarMap {}".format(func.name, etype, receiver, params_map))
        log(self.logger, msg)
        args = []
        initial_depth = self.depth
        self.depth += 1
        named_arguments_started = False
        for param in func.params:
            expr_type = tp.substitute_type(param.get_type(), params_map)
            gen_bottom = expr_type.is_wildcard() or (
                    expr_type.is_parameterized() and expr_type.has_wildcards())
            if not param.vararg:
                # The `inline fun ok(s: () -> Unit) { inner(s) }` will make `s` as gen_variable()
                # Which is the same path that usually generates `inline fun bad(s: () -> Unit) = s` (illegal)
                if param.default:
                    omit = (
                            not (self.language in ['kotlin', 'scala'] and
                                 ut.random.bool()) and
                            self._inline_edge_allowed(func, param.name)
                    )
                    if omit:
                        self._record_inline_edge(func, param.name)
                    else:
                        self.context.push_call_context(FunctionCallParamGeneration(func, param))
                        try:
                            arg = self.generate_expr(expr_type, only_leaves,
                                                     gen_bottom=gen_bottom)
                        finally:
                            self.context.pop_call_context()
                        args.append(ast.CallArgument(arg, name=param.name))
                    named_arguments_started = True  # default omitted, or one named was already emitted
                else:
                    self.context.push_call_context(FunctionCallParamGeneration(func, param))
                    try:
                        arg = self.generate_expr(expr_type, only_leaves,
                                                 gen_bottom=gen_bottom)
                    finally:
                        self.context.pop_call_context()
                    args.append(ast.CallArgument(arg, name=param.name if named_arguments_started else None))

            else:
                # This param is a vararg, so provide a random number of
                # arguments.
                for _ in range(ut.random.integer(0, 3)):
                    args.append(ast.CallArgument(
                        self.generate_expr(
                            expr_type.type_args[0],
                            only_leaves,
                            gen_bottom=gen_bottom)))
        self.depth = initial_depth
        type_args = (
            []
            if not func.is_parameterized()
            else [
                func_type_map[t_param]
                for t_param in func.type_parameters
            ]
        )
        return ast.FunctionCall(func.name, args, receiver,
                                type_args=type_args)

    # Where

    def _gen_func_call_ref(self,
                           etype: tp.Type,
                           only_leaves: bool = False,
                           subtype: bool = False) -> ast.FunctionCall | None:
        """Generate a function call from a reference.

        This function searches for variables and receivers in current scope.

        Args:
            etype: the type that the function call should return.
            only_leaves: do not generate new leaves except from `expr`.
            subtype: The returned type could be a subtype of `etype`.
        Example:
              Generate Kotlin code::

                  class C(private val p: () -> Int = { 1 }) {
                      public inline fun bad(): Int {
                          return p()
                      }
                  }



        """
        # Tuple of signature, name, receiver
        refs = []
        # Search for function references in current scope
        variables = self.context.get_vars(self.namespace).values()
        if self._inside_java_lambda:
            variables = list(filter(
                lambda v: (getattr(v, 'is_final', False) or (
                        v not in self.context.get_vars(self.namespace[:-1]).values())),
                variables))
        for var in variables:
            if not self._allowed_by_explicit_imports_only_in_generation_paths_checker(var):
                continue
            var_type = var.get_type()
            if not getattr(var_type, 'is_function_type', lambda: False)():
                continue
            if not self._call_site_visibility_allowed_by_public_api_inline_checkers(var):
                continue
            ret_type = var_type.type_args[-1]
            if (subtype and ret_type.is_assignable(etype)) or ret_type == etype:
                refs.append((var_type, var.name, None))

        if not refs:
            # Detect receivers
            objs = self._get_matching_objects(etype, subtype, 'fields',
                                              signature=False, func_ref=True)
            refs = [(tp.substitute_type(
                obj.attr_decl.get_type(), obj.receiver_inst),
                     obj.attr_decl.name,
                     obj.receiver_expr)
                for obj in objs
            ]

        if not refs:
            return None

        signature, name, receiver = ut.random.choice(refs)

        # Generate arguments
        args = []
        initial_depth = self.depth
        self.depth += 1
        for param_type in signature.type_args[:-1]:
            gen_bottom = param_type.is_wildcard() or (
                    param_type.is_parameterized() and param_type.has_wildcards())
            arg = self.generate_expr(param_type, only_leaves,
                                     gen_bottom=gen_bottom, sam_coercion=False)
            args.append(ast.CallArgument(arg))
        self.depth = initial_depth
        return ast.FunctionCall(name, args, receiver=receiver,
                                is_ref_call=True)

    # pylint: disable=unused-argument
    def gen_new(self,
                etype: tp.Type,
                only_leaves: bool = False,
                subtype: bool = True,
                sam_coercion: bool = False
                ) -> ast.New | CallableValueExpr | ast.BottomConstant:
        """Create a new object of a given type.

        This could be:
            * Function type
            * SAM type
            * Parameterized Type
            * Simple Classifier Type

        Args:
            etype: the type for which we want to create an object
            only_leaves: do not generate new leaves except from `expr`.
            subtype: The type could be a subtype of `etype`.
            sam_coercion: Apply sam coercion if possible.
        """

        if getattr(etype, 'is_function_type', lambda: False)():
            return self._gen_func_ref_lambda(etype, only_leaves=only_leaves)

        # Apply SAM coercion
        if (sam_coercion and tu.is_sam(self.context, etype)
                and ut.random.bool(cfg.prob.sam_coercion)):
            type_var_map = tu.get_type_var_map_from_ptype(etype)
            sam_sig_etype = tu.find_sam_fun_signature(
                self.context,
                etype,
                self.bt_factory.get_function_type,
                type_var_map=type_var_map
            )
            if sam_sig_etype:
                return self._gen_func_ref_lambda(sam_sig_etype,
                                                 only_leaves=only_leaves)

        class_decl = self._get_subclass(etype, subtype)
        if isinstance(etype, tp.ParameterizedType):
            etype = etype.to_variance_free()
        news = {
            self.bt_factory.get_any_type(): ast.New(
                self.bt_factory.get_any_type(), args=[]),
            self.bt_factory.get_void_type(): ast.New(
                self.bt_factory.get_void_type(), args=[])
        }
        con = news.get(etype)
        if con is not None:
            return con

        # No class was found corresponding to the given type. Probably,
        # the given type is a type parameter. So, if this type parameter has
        # a bound, generate a value of this bound. Otherwise, generate a bottom
        # value.
        if class_decl is None or etype.name in self._blacklisted_classes:
            t = etype
            # If the etype corresponds to a type variable not belonging to
            # to the current namespace, then create a bottom constant
            # whose type is unknown. This means that the corresponding
            # translator won't perform cast on this constant.
            if etype.is_type_var() and (
                    etype.name not in self._get_type_variable_names()):
                t = None
            return ast.BottomConstant(t)

        if etype.is_type_constructor():
            etype, _ = tu.instantiate_type_constructor(
                etype, self.get_types(),
                disable_variance_functions=self.disable_variance_functions,
                enable_pecs=self.enable_pecs)
        if class_decl.is_parameterized() and (
                class_decl.get_type().name != etype.name):
            etype, _ = tu.instantiate_type_constructor(
                class_decl.get_type(), self.get_types(),
                disable_variance_functions=self.disable_variance_functions,
                enable_pecs=self.enable_pecs)
        # If the matching class is a parameterized one, we need to create
        # a map mapping the class's type parameters with the corresponding
        # type arguments as given by the `etype` variable.
        type_param_map = (
            {} if not class_decl.is_parameterized()
            else {t_p: etype.type_args[i]
                  for i, t_p in enumerate(class_decl.type_parameters)}
        )
        initial_depth = self.depth
        self.depth += 1
        args = []
        prev = self._new_from_class
        self._new_from_class = None
        for field in class_decl.fields:
            expr_type = tp.substitute_type(field.get_type(), type_param_map)
            # Generate a bottom value, if we are in this case:
            # class A(val x: A)
            # Generating a bottom constants prevents us from infinite loops.
            gen_bottom = expr_type.name == etype.name or (self.depth > (
                    cfg.limits.max_depth * 2) and not expr_type.is_primitive())
            args.append(self.generate_expr(expr_type, only_leaves,
                                           subtype=False,
                                           gen_bottom=gen_bottom,
                                           sam_coercion=True))
        self._new_from_class = prev
        self.depth = initial_depth
        new_type = class_decl.get_type()
        if class_decl.is_parameterized():
            new_type = new_type.new(etype.type_args)
        return ast.New(new_type, args)

    # Where

    def _get_subclass(self,
                      etype: tp.Type,
                      subtype: bool = True) -> ast.ClassDeclaration | None:
        """"Find a subclass that is a subtype of the given type and is a
        regular class.

        Args:
            etype: the type for which we are searching for subclasses.
            subtype: The type could be a subtype of `etype`.
        """
        class_decls = self.context.get_classes(self.namespace).values()
        # Get all classes that are subtype of the given type, and there
        # are regular classes (no interfaces or abstract classes).
        subclasses = []
        for c in class_decls:
            if c.class_type != ast.ClassDeclaration.REGULAR:
                continue
            if not self._allowed_by_explicit_imports_only_in_generation_paths_checker(c):
                continue
            if c.is_parameterized():
                t_con = getattr(etype, 't_constructor', None)
                if c.get_type() == t_con or (
                        subtype and c.get_type().is_subtype(etype)):
                    subclasses.append(c)
            else:
                if c.get_type() == etype or (
                        subtype and c.get_type().is_subtype(etype)):
                    subclasses.append(c)
        if not subclasses:
            return None
        # FIXME what happens if subclasses is empty?
        # it may happens due to ParameterizedType with TypeParameters as targs
        return ut.random.choice(
            [s for s in subclasses if s.name == etype.name] or subclasses)

    # And

    def _gen_func_ref_lambda(self, etype: tp.ParameterizedType,
                             only_leaves: bool = False
                             ) -> CallableValueExpr:
        """Generate a function reference or a lambda for a given signature.

        Args:
            etype: signature

        Returns:
            ast.Lambda or ast.FunctionReference
        """
        # We are unable to produce function references in super calls.
        if ut.random.bool(cfg.prob.func_ref) and not self._in_super_call:
            func_ref = self._gen_func_ref(etype, only_leaves=only_leaves)
            if func_ref:
                return func_ref

        # Generate Lambda
        ret_type, params = self._gen_ret_and_paramas_from_sig(etype, True)
        return self.gen_lambda(etype=ret_type, params=params,
                               only_leaves=only_leaves)

    def _without_generic_func_refs(self, expr: ast.Expr,
                                   only_leaves: bool = False) -> ast.Expr:
        """Replace the references to generic functions that make up the value
        of `expr` (possibly through `if` branches) with lambdas.

        Kotlin infers the type arguments of a reference to a generic function
        (`x::f`) only from its expected type, so `expr` must not contain such
        a reference where there is none, e.g. as an operand of `==`.
        """
        if self.language != 'kotlin':
            return expr
        if isinstance(expr, ast.FunctionReference):
            decl = expr.target_decl
            if not (isinstance(decl, ast.FunctionDeclaration) and
                    decl.is_parameterized()):
                return expr
            ret_type, params = self._gen_ret_and_paramas_from_sig(
                expr.signature, True)
            return self.gen_lambda(etype=ret_type, params=params,
                                   only_leaves=only_leaves)
        if isinstance(expr, ast.Conditional):
            expr.true_branch = self._without_generic_func_refs(
                expr.true_branch, only_leaves)
            expr.false_branch = self._without_generic_func_refs(
                expr.false_branch, only_leaves)
        elif isinstance(expr, ast.Block) and expr.body:
            expr.body[-1] = self._without_generic_func_refs(expr.body[-1],
                                                            only_leaves)
        return expr

    # Where

    def _gen_func_ref(self, etype: tp.Type,
                      only_leaves: bool = False) -> ast.FunctionReference | None:
        """Generate a function reference.

        1. Functions in current scope and global scope, or methods that have
            a receiver in current scope.
        2. Create receiver for a function reference.
        3. Create a new function.

        Args:
            etype: signature for function reference
        """
        # Get function references from functions in the current scope or
        # methods that have a receiver in the current scope.
        refs = []
        funcs = self._get_matching_function_declarations(
            etype, False, signature=True)
        for func in funcs:
            if func.attr_decl.name == self.namespace[-1]:
                continue
            name = str(func.attr_decl.name)
            # Receivers can't be emitted as `::src.d1.name`
            # only as `receiver::name` (in Kotlin)
            if (func.receiver_expr is None and
                    not self.context.name_is_local(name)):
                continue
            ref = ast.FunctionReference(
                func.attr_decl.name, func.receiver_expr, etype,
                target_decl=func.attr_decl)
            if not self._inline_edge_allowed(ref.target_decl):
                continue
            refs.append(ref)

        if refs:
            ref = ut.random.choice(refs)
            self._record_inline_edge(ref.target_decl)
            return ref

        ref = None
        # NOTE a maximum recursion error may occur.
        # Get function references from methods of classes.
        # ie create receiver
        type_fun = self._get_matching_class(
            etype, subtype=False, attr_name='functions', signature=True)

        # Generate a matching function.
        if not type_fun:
            type_fun = self._gen_matching_func(
                etype, not_void=True, signature=True)

        if type_fun:
            receiver = (
                None if type_fun.receiver_t is None
                else self.generate_expr(type_fun.receiver_t,
                                        only_leaves=only_leaves)
            )
            ref = ast.FunctionReference(
                type_fun.attr_decl.name, receiver, etype,
                target_decl=type_fun.attr_decl)
            if not self._inline_edge_allowed(ref.target_decl):
                return None
            self._record_inline_edge(ref.target_decl)

        return ref

    ### Standard API of Generator ###

    def get_generators(self,
                       expr_type: tp.Type,
                       only_leaves: bool,
                       subtype: bool,
                       exclude_var: bool,
                       sam_coercion: bool = False) -> list[ExpressionGenerator]:
        """Get candidate generators for the given type.

        Args:
            expr_type: targeted type.
            only_leaves: do not generate new leaves except from `expr`.
            subtype: The type of the generated expression could be a subtype
                of `expr_type`.
            exclude_var: if this option is false, then it could assign the
                generated expression into a variable, and return that
                variable reference.
            sam_coercion: Enable sam coercion.

        Returns:
            A list of generator functions
        """

        def gen_variable(etype: tp.Type) -> ast.Variable:
            return self.gen_variable(etype, only_leaves, subtype)

        def gen_fun_call(etype: tp.Type) -> ast.FunctionCall:
            return self.gen_func_call(etype, only_leaves=only_leaves,
                                      subtype=subtype)

        # Do not generate new nodes in context.
        leaf_canidates = [
            lambda x: self.gen_new(x, only_leaves, subtype,
                                   sam_coercion=sam_coercion),
        ]
        constant_candidates = {
            self.bt_factory.get_number_type().name: gens.gen_integer_constant,
            self.bt_factory.get_integer_type().name: gens.gen_integer_constant,
            self.bt_factory.get_big_integer_type().name: gens.gen_integer_constant,
            self.bt_factory.get_byte_type().name: gens.gen_integer_constant,
            self.bt_factory.get_short_type().name: gens.gen_integer_constant,
            self.bt_factory.get_long_type().name: gens.gen_integer_constant,
            self.bt_factory.get_float_type().name: gens.gen_real_constant,
            self.bt_factory.get_double_type().name: gens.gen_real_constant,
            self.bt_factory.get_big_decimal_type().name: gens.gen_real_constant,
            self.bt_factory.get_char_type().name: gens.gen_char_constant,
            self.bt_factory.get_string_type().name: gens.gen_string_constant,
            self.bt_factory.get_boolean_type().name: gens.gen_bool_constant,
            self.bt_factory.get_array_type().name: (
                lambda x: self.gen_array_expr(x, only_leaves, subtype=subtype)
            ),
        }
        binary_ops = {
            self.bt_factory.get_boolean_type(): [
                lambda x: self.gen_logical_expr(x, only_leaves),
                lambda x: self.gen_equality_expr(x, only_leaves),
                lambda x: self.gen_comparison_expr(x, only_leaves)
            ],
        }
        other_candidates = [
            lambda x: self.gen_field_access(x, only_leaves, subtype),
            lambda x: self.gen_conditional(x, only_leaves=only_leaves,
                                           subtype=subtype),
            lambda x: self.gen_is_expr(x, only_leaves=only_leaves,
                                       subtype=subtype),
            gen_fun_call,
            gen_variable
        ]

        if expr_type == self.bt_factory.get_void_type():
            # The assignment operator in Java evaluates to the assigned value.
            # if self.language == 'java':
            #    return [gen_fun_call]
            if not self._var_decls_allowed():
                # gen_assignment's last fallback declares a 'var' when nothing assignable is in scope
                return [gen_fun_call]
            return [gen_fun_call,
                    lambda x: self.gen_assignment(x, only_leaves)]

        if self.depth >= cfg.limits.max_depth or only_leaves:
            gen_con = constant_candidates.get(expr_type.name)
            if gen_con is not None:
                return [gen_con]
            gen_var = (
                    self._vars_in_context.get(
                        self.namespace, 0) < cfg.limits.max_var_decls and not
                    only_leaves and not exclude_var)
            if gen_var:
                # Decide if we can generate a variable.
                # If the maximum numbers of variables in a specific context
                # has been reached, or we have previously declared a variable
                # of a specific type, then we should avoid variable creation.
                leaf_canidates.append(gen_variable)
            return leaf_canidates
        con_candidate = constant_candidates.get(expr_type.name)
        if con_candidate is not None:
            candidates = [con_candidate] + binary_ops.get(expr_type, [])
            if not exclude_var:
                candidates.append(gen_variable)
        else:
            candidates = leaf_canidates
        return other_candidates + candidates

    def get_types(self,
                  ret_types: bool = True,
                  exclude_arrays: bool = False,
                  exclude_covariants: bool = False,
                  exclude_contravariants: bool = False,
                  exclude_type_vars: bool = False,
                  exclude_function_types: bool = False) -> list[tp.Type]:
        """Get all available types.

        Including user-defined types, built-ins, and function types.
        Note that this may include Type Constructors.

        Args:
            ret_types: use non-nothing built-in types (use this option if you
                want to generate a return type).
            exclude_arrays: exclude array types.
            exclude_covariants: exclude covariant type parameters.
            exclude_contravariants: exclude contravariant type parameters.
            exclude_type_vars: exclude type variables.
            exclude_function_types: exclude function types.

        Returns:
            A list of available types.
        """
        usr_types = [
            c.get_type()
            for c in self.context.get_classes(self.namespace).values()
            if self._allowed_by_explicit_imports_only_in_generation_paths_checker(c)
        ]
        type_params = []
        if not exclude_type_vars:
            for t_param in self.context.get_types(self.namespace).values():
                variance = getattr(t_param, 'variance', None)
                if exclude_covariants and variance == tp.Covariant:
                    continue
                if exclude_contravariants and variance == tp.Contravariant:
                    continue
                type_params.append(t_param)

        if type_params and ut.random.bool():
            return type_params

        builtins = list(self.ret_builtin_types
                        if ret_types
                        else self.builtin_types)
        if exclude_arrays:
            builtins = [
                t for t in builtins
                if t.name != self.bt_factory.get_array_type().name
            ]
        if exclude_function_types:
            return usr_types + builtins
        return usr_types + builtins + self.function_types

    def select_type(self,
                    ret_types: bool = True,
                    exclude_arrays: bool = False,
                    exclude_covariants: bool = False,
                    exclude_contravariants: bool = False,
                    exclude_type_vars: bool = False,
                    exclude_function_types: bool = False) -> tp.Type:
        """Select a type from the all available types.

        It will always instantiating type constructors to parameterized types.

        Args:
            ret_types: use non-nothing built-in types (use this option if you
                want to generate a return type).
            exclude_arrays: exclude array types.
            exclude_covariants: exclude covariant type parameters.
            exclude_contravariants: exclude contravariant type parameters.
            exclude_type_vars: exclude type variables.
            exclude_function_types: exclude function types.

        Returns:
            Returns a type.
        """
        types = self.get_types(ret_types=ret_types,
                               exclude_arrays=exclude_arrays,
                               exclude_covariants=exclude_covariants,
                               exclude_contravariants=exclude_contravariants,
                               exclude_type_vars=exclude_type_vars,
                               exclude_function_types=exclude_function_types)
        stype = ut.random.choice(types)
        if stype.is_type_constructor():
            exclude_targ_type_vars = (
                stype.name == self.bt_factory.get_array_type().name)
            stype, _ = tu.instantiate_type_constructor(
                stype, self.get_types(exclude_arrays=True,
                                      exclude_covariants=True,
                                      exclude_contravariants=True,
                                      exclude_type_vars=exclude_targ_type_vars,
                                      exclude_function_types=exclude_function_types),
                enable_pecs=self.enable_pecs,
                disable_variance_functions=self.disable_variance_functions,
                variance_choices={}
            )
            msg = "Instantiating type constructor {}".format(stype)
            log(self.logger, msg)
        return stype

    def gen_type_params(self,
                        count: int | None = None,
                        with_variance: bool = False,
                        blacklist: list[str] | None = None,
                        for_function: bool = False,
                        for_inline_function: bool = False) -> list[tp.TypeParameter]:
        """Generate a list containing type parameters

        Args:
            count: number of type parameters, if none it randomly select the
                number of type parameters.
            with_variance: enable variance
            blacklist: a list of type parameter names
            for_function: create type parameters for parameterized functions
        """
        if not count and ut.random.bool():
            return []
        type_params = []
        type_param_names = blacklist or []
        variances = [tp.Invariant, tp.Covariant, tp.Contravariant]
        # A requested count may exceed the configured limit, e.g. when etype
        # is Function3<T1, T2, T3, F_N> and every type variable needs its own
        # type parameter.
        limit = max(count or 0, cfg.limits.max_type_params)
        if limit < 1:
            return []
        for _ in range(ut.random.integer(count or 1, limit)):
            name = ut.random.caps(blacklist=type_param_names)
            type_param_names.append(name)
            if for_function:
                # OK we do this trick for type parameters corresponding to
                # functions in order to avoid conflicts with type variables
                # of classes. TODO: consider being less conservative.
                name = "F_" + name
            variance = None
            if with_variance and ut.random.bool():
                variance = ut.random.choice(variances)
            reified = (for_inline_function and
                       ut.random.bool(cfg.prob.reified_type_parameters))
            bound = None
            if ut.random.bool(cfg.prob.bounded_type_parameters):
                exclude_covariants = variance == tp.Contravariant or for_function
                exclude_contravariants = True
                bound = self.select_type(
                    exclude_arrays=True,
                    exclude_covariants=exclude_covariants,
                    exclude_contravariants=exclude_contravariants
                )
                if reified and self._bound_not_reifiable(bound, type_params):
                    bound = self.select_type(
                        exclude_arrays=True,
                        exclude_type_vars=True,
                        exclude_covariants=exclude_covariants,
                        exclude_contravariants=exclude_contravariants
                    )
                if bound.is_primitive():
                    bound = bound.box_type()
            type_param = tp.TypeParameter(name, variance=variance, bound=bound, reified=reified)
            # Add type parameter to context.
            self.context.add_type(self.namespace, type_param.name, type_param)
            type_params.append(type_param)
        return type_params

    @staticmethod
    def _bound_not_reifiable(bound: tp.Type,
                             siblings: list[tp.TypeParameter]) -> bool:
        """Whether no reifiable type satisfies `bound`.

        Only the type parameter itself and `Nothing` satisfy a bound that is
        a type parameter from outside the declaration (e.g. of the enclosing
        class), and neither may be a reified type argument.  A sibling type
        parameter is fine: `_compute_type_variable_assignments` gives it a
        reifiable type argument, unless its own bounds lead outside.
        """
        while bound is not None and bound.is_type_var():
            if bound not in siblings:
                return True
            bound = bound.bound
        return False

    ### Internal helper functions ###

    def _get_type_variable_names(self) -> list[str]:
        """Get the name of type variables that are in place in the current
        namespace.
        """
        return list(self.context.get_types(self.namespace).keys())

    def _get_func_ret_type(self,
                           params: list[ast.ParameterDeclaration],
                           etype: tp.Type | None,
                           not_void: bool = False) -> tp.Type:
        """Get return type for a function or lambda.

        Args:
            params: function parameters.
            etype: use this type as the return type
            not_void: do not return void
        """
        if etype is not None:
            return etype
        param_types = [p.param_type for p in params
                       if getattr(p.param_type,
                                  'variance', None) != tp.Contravariant]
        if param_types and ut.random.bool():
            return ut.random.choice(param_types)
        return self.select_type(exclude_contravariants=True)

    def _get_class(self,
                   etype: tp.Type
                   ) -> tuple[ast.ClassDeclaration, tu.TypeVarMap] | None:
        """Find the class declaration for a given type.
        """
        # Get class declaration based on the given type.
        class_decls = self.context.get_classes(self.namespace).values()
        for c in class_decls:
            cls_type = c.get_type()
            t_con = getattr(etype, 't_constructor', None)
            # or t == t_con: If etype is a parameterized type (i.e.,
            # getattr(etype, 't_constructor', None) != None), we need to
            # get the class corresponding to its type constructor.
            if cls_type.name == etype.name or cls_type == t_con:
                if c.is_parameterized():
                    type_var_map = {
                        t_param: etype.type_args[i]
                        for i, t_param in enumerate(c.type_parameters)
                    }
                else:
                    type_var_map = {}
                return c, type_var_map
        return None

    def _classify_receiver(
            self, receiver_t: tp.Type | None,
            callee: ast.FunctionDeclaration
    ) -> _ReceiverClassification:
        """Classify a fresh receiver for the inline cycle detection X dispatch interactions."""
        if receiver_t is None:
            return _ReceiverClassification.NOT_RECEIVER

        if receiver_t.is_type_var():
            assert False
            # This is reached via alternative path, but actually closer to EFFECTIVELY_FINAL
            return _ReceiverClassification.CANT_DISPROVE_FINAL

        if callee.is_final:
            return _ReceiverClassification.EFFECTIVELY_FINAL

        class_info = self._get_class(receiver_t)
        if class_info is not None:
            class_decl, _ = class_info
            if class_decl.is_regular() and class_decl.is_final:
                return _ReceiverClassification.EFFECTIVELY_FINAL

            if class_decl.is_regular():
                return _ReceiverClassification.OPEN_REGULAR
            return _ReceiverClassification.INTERFACE_OR_ABSTRACT

        return _ReceiverClassification.CANT_DISPROVE_FINAL

    def _gen_fresh_receiver(self, type_fun: gu.AttrAccessInfo,
                            only_leaves: bool = False) -> ast.Expr | None:
        """Generate the receiver used by the fresh-callee fallback."""
        receiver_t = type_fun.receiver_t
        if self.language != 'kotlin':
            return (
                None if receiver_t is None
                else self.generate_expr(receiver_t, only_leaves)
            )

        classification = self._classify_receiver(
            receiver_t, type_fun.attr_decl)
        if classification == _ReceiverClassification.NOT_RECEIVER:
            return None

        if classification == _ReceiverClassification.EFFECTIVELY_FINAL:
            return self.generate_expr(receiver_t, only_leaves)

        if classification in (
                _ReceiverClassification.OPEN_REGULAR,
                _ReceiverClassification.CANT_DISPROVE_FINAL):
            probability = cfg.prob.receiver_ascribe_prob_open_regular
        else:
            assert classification == _ReceiverClassification.INTERFACE_OR_ABSTRACT
            probability = cfg.prob.receiver_ascribe_prob_interface_abstract

        enforce_explicit_type = ut.random.bool(probability)
        if not enforce_explicit_type:
            return self.generate_expr(receiver_t, only_leaves, subtype=False)

        receiver = self.generate_expr(receiver_t, only_leaves, subtype=True)
        if (
                isinstance(receiver, ast.EnforceTypeViaCast) and
                receiver.target_type == receiver_t
        ) or (
                isinstance(receiver, ast.BottomConstant) and
                receiver.t == receiver_t
        ):
            return receiver
        return ast.EnforceTypeViaCast(receiver, receiver_t)

    def _get_var_type_to_search(
            self, var_type: tp.Type
    ) -> tp.Object | tp.SimpleClassifier | tp.ParameterizedType | None:
        """Get the type that we want to search for.

        We exclude:
            * built-ins
            * type variables/wildcards without bounds
            * type variables/wildcards with bounds to a type variable

        Args:
            var_type: The type of the variable.

        Returns:
            var_type or None
        """
        # We are only interested in variables of class types.
        if tu.is_builtin(var_type, self.bt_factory):
            return None
        if var_type.is_type_var() or var_type.is_wildcard():
            args = [] if var_type.is_wildcard() else [self.bt_factory]
            bound = var_type.get_bound_rec(*args)
            if not bound or tu.is_builtin(bound, self.bt_factory) or (
                    isinstance(bound, tp.TypeParameter)):
                return None
            var_type = bound
        assert isinstance(var_type, (tp.Object, tp.SimpleClassifier,
                                     tp.ParameterizedType))
        return var_type

    def _get_vars_of_function_types(
            self, etype: tp.Type) -> list[ast.Variable | ast.FieldAccess]:
        """Get a variable or a field access whose type is a function type.

        Args:
            etype: function signature

        Returns:
            ast.Variable or ast.FieldAccess
        """
        refs = []

        # Get variables without receivers
        variables = list(self.context.get_vars(self.namespace).values())
        if self._inside_java_lambda:
            variables = list(filter(
                lambda v: (getattr(v, 'is_final', False) or (
                        v not in self.context.get_vars(self.namespace[:-1]).values())),
                variables))
        variables += list(self.context.get_vars(
            ('global',), only_current=True).values())
        for var_decl in variables:
            if not self._call_site_visibility_allowed_by_public_api_inline_checkers(var_decl):
                continue
            var_type = var_decl.get_type()
            var = ast.Variable(var_decl.name)
            if var_type == etype:
                refs.append(var)

        # field accesses
        objs = self._get_matching_objects(
            etype, False, 'fields', func_ref=True, signature=True)
        for obj in objs:
            refs.append(ast.FieldAccess(obj.receiver_expr, obj.attr_decl.name))

        return refs

    # helper generators

    def _gen_func_params(self) -> list[ast.ParameterDeclaration]:
        """Generate parameters for a function or for a lambda.
        """
        params = []
        arr_index = None
        vararg_found = False
        vararg = None
        for i in range(ut.random.integer(0, cfg.limits.fn.max_params)):
            param = self.gen_param_decl()
            # If the type of the parameter is an array consider make it
            # a vararg.
            if not vararg_found and self._can_vararg_param(param) and (
                    ut.random.bool()):
                param.vararg = True
                arr_index = i
                vararg = param
                vararg_found = True
            params.append(param)
        len_p = len(params)
        # If one of the parameters is a vararg, then place it to the back.
        if arr_index is not None and arr_index != len_p - 1:
            params[len_p - 1], params[arr_index] = vararg, params[len_p - 1]
        return params

    # Where

    def _can_vararg_param(self, param: ast.ParameterDeclaration) -> bool:
        """Check if a parameter can be vararg.
        """
        if self.language == 'kotlin':
            # TODO theosotr Can we do this in a better way? without hardcode?
            # Actually in Kotlin, the type of varargs is Array<out T>.
            # So, until we add support for use-site variance, we support
            # varargs for 'primitive' types only which kotlinc treats them
            # as specialized arrays.
            t_constructor = getattr(param.get_type(), 't_constructor', None)
            return isinstance(t_constructor, kt.SpecializedArrayType)
        elif self.language == "scala":
            return param.get_type().name == "Seq"
        else:
            # A vararg is actually a syntactic sugar for a parameter whose type
            # is an array of something.
            return param.get_type().name == 'Array'

    def _gen_func_body(
            self, ret_type: tp.Type,
            func: ast.FunctionDeclaration | None = None
    ) -> ast.Block | ast.Expr:
        """Generate the body of a function or a lambda.

        Args:
            ret_type: Return type of the function

        Returns:
            ast.Block or ast.Expr
        """
        is_void = ret_type == self.bt_factory.get_void_type()
        expr_type = self.select_type(ret_types=False) if is_void else ret_type
        with self.context.call_contexts(
                subtree_pushed_call_context=[
                    InliningSource(func, IrFunctionBodyStub())
                    if (
                            isinstance(func, ast.FunctionDeclaration) and
                            func.is_inline
                    )
                    else None,
                    FunctionBodyGeneration(func),
                    PublicApiInlineBody(func)
                    if (
                            isinstance(func, ast.FunctionDeclaration) and
                            func.is_inline and
                            func.visibility.resolve().is_public_api
                    )
                    else None
                ]
        ):
            expr = self.generate_expr(expr_type)
            if is_void:
                # The last expression of a Unit body is a statement, so it has
                # no expected type.
                expr = self._without_generic_func_refs(expr)
            decls = list(self.context.get_declarations(
                self.namespace, True).values())
            var_decls = [d for d in decls
                         if not isinstance(d, ast.ParameterDeclaration)]
            if (not var_decls and ret_type != self.bt_factory.get_void_type()):
                # The function does not contain any declarations and its return
                # type is not Unit. So, we can create an expression-based function.
                body = expr if ut.random.bool(cfg.prob.function_expr) else \
                    ast.Block([expr])
            else:
                exprs, decls = self._gen_side_effects(func)
                body = ast.Block(decls + exprs + [expr])

        return body

    # Where

    def _gen_side_effects(
            self, func: ast.FunctionDeclaration | None = None
    ) -> tuple[list[ast.Expr], list[ast.Declaration]]:
        """Generate expressions with side-effects for function bodies.

        Example side-effects: assignment, variable declaration, etc.
        """
        exprs = []
        for _ in range(ut.random.integer(0, cfg.limits.fn.max_side_effects)):
            expr = self.generate_expr(self.bt_factory.get_void_type())
            if expr:
                exprs.append(expr)
        # These are the new declarations that we created as part of the side-
        # effects.
        decls = self.context.get_declarations(self.namespace, True).values()
        decls = [d for d in decls
                 if not isinstance(d, ast.ParameterDeclaration)]
        return exprs, decls

    def _gen_ret_and_paramas_from_sig(
            self, etype: tp.ParameterizedType, inside_lambda: bool = False
    ) -> tuple[tp.Type, list[ast.ParameterDeclaration]]:
        """Generate parameters from signature and return them along with return
        type.

        Args:
            etype: signature type
            inside_lambda: true if we want to generate parameters for a lambda
        """
        if inside_lambda:
            prev_inside_java_lamdba = self._inside_java_lambda
            self._inside_java_lambda = self.language == "java"
        params = [self.gen_param_decl(et) for et in etype.type_args[:-1]]
        if inside_lambda:
            self._inside_java_lambda = prev_inside_java_lamdba
        ret_type = etype.type_args[-1]
        return ret_type, params

    # Matching functions

    def _get_matching_objects(self,
                              etype: tp.Type,
                              subtype: bool,
                              attr_name: str,
                              func_ref: bool = False,
                              signature: bool = False
                              ) -> list[gu.AttrReceiverInfo]:
        """Get objects that have an attribute of attr_name that is/return etype.

        This function essentially searches for variables containing objects
        whose class has either a field of a specific value or a function that
        return a particular value.

        As for func_ref and signatures there are the following scenarios:

        1. func_ref = True and signature = False and attr_name = fields
            -> find function references that return etype
        2. func_ref = False and signature = True and attr_name = functions
            -> find functions that have the given signature
        2. func_ref = True and signature = True and attr_name = fields
            -> find functions references that return etype (etype is signature)

        Args:
            etype: the targeted type that we are searching. Functions should
                return that type.
            subtype: The type of matching attribute could be a subtype of
                `etype`.
            attr_name: 'fields' or 'functions'
            func_ref: look for function reference variables
            signature: etype is a signature.

        Returns:
            AttrReceiverInfo
        """
        decls = []
        variables = self.context.get_vars(self.namespace).values()
        if self._inside_java_lambda:
            variables = list(filter(
                lambda v: (getattr(v, 'is_final', False) or (
                        v not in self.context.get_vars(self.namespace[:-1]).values())),
                variables))
        for var in variables:
            if not self._allowed_by_explicit_imports_only_in_generation_paths_checker(var):
                continue
            if not self._call_site_visibility_allowed_by_public_api_inline_checkers(var):
                continue
            original_var_type = var.get_type()
            var_type = self._get_var_type_to_search(original_var_type)
            if not var_type:
                continue
            if isinstance(getattr(var_type, 't_constructor', None),
                          self.function_type):
                continue
            cls, type_map_var = self._get_class(var_type)
            for attr in self._get_class_attributes(cls, attr_name):
                if (
                        attr_name == 'functions' and
                        not signature and
                        not self._inline_edge_allowed(attr)):
                    continue
                attr_type = tp.substitute_type(
                    attr.get_type(), type_map_var)
                if attr_type == self.bt_factory.get_void_type():
                    continue
                if func_ref:
                    if not getattr(attr_type, 'is_function_type',
                                   lambda: False)():
                        continue

                if attr_name == 'functions':
                    fun_type_var_map = {}
                    if attr.is_parameterized():
                        func_type_var_map = tu.unify_types(
                            etype, attr.get_type(), self.bt_factory)
                        if not func_type_var_map:
                            continue
                        # Here we do the following. The retrieved attribute
                        # is a parameterized function. So, we need to
                        # instantiate it with some type arguments. However,
                        # note that if the matching object belongs to a
                        # parameterized class, we need to consider the
                        # following case:
                        #
                        # A<T> {
                        #   fun <X: T> foo(): X
                        # }
                        # val a = new A<String>()
                        # a.foo() -> here the type argument of the function
                        # `foo` should be a subtype of String, as the type of
                        # the receiver is A<String> and as a result the bound
                        # type variable X is String.
                        type_var_bounds = {}
                        for t_param in attr.type_parameters:
                            bound = t_param.bound
                            if bound is None:
                                continue
                            if bound.has_type_variables():
                                # Substitute the bound of the function type
                                # parameter with type assignment map of the
                                # receiver class.
                                bound = tp.substitute_type(bound, type_map_var)
                                if func_type_var_map.get(
                                        t_param, bound) != bound:
                                    continue
                                # A projected receiver (`A<out X>`) makes
                                # Kotlin capture the projection in the bound,
                                # e.g. `Box<CapturedType(out X)>`, which an
                                # explicit type argument rarely satisfies.
                                if bound.is_wildcard() or (
                                        bound.is_parameterized() and
                                        bound.has_wildcards()):
                                    type_var_bounds = None
                                    break
                                if not bound.has_type_variables():
                                    type_var_bounds[t_param] = bound
                        if type_var_bounds is None:
                            continue
                        type_var_bounds.update(type_map_var)
                        type_var_bounds.update(fun_type_var_map)
                        fun_type_var_map = tu.instantiate_parameterized_function(
                            attr.type_parameters, self.get_types(),
                            type_var_map=type_var_bounds, only_regular=True
                        )
                        if not tu.reified_args_are_valid(attr.type_parameters,
                                                         fun_type_var_map):
                            continue
                    else:
                        fun_type_var_map = {}
                    type_map_var.update(fun_type_var_map)

                if not self._is_sigtype_compatible(
                        attr, etype, type_map_var,
                        signature and not func_ref,
                        subtype,
                        lambda x, y: (
                                tp.substitute_type(
                                    x.get_type(), y).type_args[-1]
                                if not signature and func_ref
                                else tp.substitute_type(x.get_type(), y)
                        )):
                    continue
                if getattr(attr, 'type_parameters', None):

                    decls.append(gu.AttrReceiverInfo(
                        self._get_matching_object_receiver(
                            var.name, original_var_type, var_type), type_map_var,
                        attr, fun_type_var_map))
                else:
                    decls.append(gu.AttrReceiverInfo(
                        self._get_matching_object_receiver(
                            var.name, original_var_type, var_type),
                        type_map_var, attr, None))
        return decls

    def _get_matching_object_receiver(
            self, name: str, original_type: tp.Type, search_type: tp.Type
    ) -> ast.Variable | ast.EnforceTypeViaCast:
        """Return an object receiver with the member-search type in Kotlin.

        A bounded type parameter is searched through its concrete bound, but
        its variable expression otherwise keeps the type-parameter type.  A
        Kotlin cast keeps the emitted receiver coherent with the declaration
        selected from that bound.  Other translators cannot represent the
        cast node and retain the historical receiver expression.
        """
        receiver = ast.Variable(name)
        if self.language == 'kotlin' and original_type != search_type:
            return ast.EnforceTypeViaCast(receiver, search_type)
        return receiver

    def _get_matching_function_declarations(self,
                                            etype: tp.Type,
                                            subtype: bool,
                                            signature: bool = False
                                            ) -> list[gu.AttrReceiverInfo]:
        """Get all available function declarations.

        This function searches functions in the current scope that return
        `etype`, and then it also searches for receivers whose class has a
        function that return `etype` (a function with a specific signature
        type).

        Args:
            etype: the return type for the function to find
                return that type.
            subtype: The return type of the function could be a subtype of
                `etype`.
            signature: etype is a signature.
        """
        functions = []
        is_nested_function = (
                self.namespace != ast.GLOBAL_NAMESPACE and
                self._last_segment(self.namespace[-2]).islower() and
                self.namespace[-2] != 'global'
        )
        # First find all top-level functions or methods included
        # in the current class.
        msg = ("Searching for function declarations that match type {};"
               " checking signature {}")
        log(self.logger, msg.format(etype, signature))
        for func in self.context.get_funcs(self.namespace).values():
            # The receiver object for this kind of functions is None.
            if func.get_type() == self.bt_factory.get_void_type():
                continue

            if not self._allowed_by_explicit_imports_only_in_generation_paths_checker(func):
                continue

            if is_nested_function and func.name in self.namespace:
                # Here, we disallow recursive calls because it may lead to
                # recursive call on lambda expressions.
                continue
            if is_nested_function and signature:
                # Here we disallow nested functions to be used as function
                # references
                continue
            if func.is_parameterized() and func.is_class_method():
                # TODO: Consider being less conservative.
                # The problem is when the class method is parameterized,
                # the receiver is parameterized, and the type parameters
                # of functions have bounds corresponding to the type parameters
                # of class.
                continue
            # Public API inline functions can't access non-public API methods
            if not self._call_site_visibility_allowed_by_public_api_inline_checkers(func):
                continue
            if not signature and not self._inline_edge_allowed(func):
                continue

            type_var_map = {}
            if func.is_parameterized():
                func_type_var_map = tu.unify_types(etype, func.get_type(),
                                                   self.bt_factory)
                if not func_type_var_map:
                    continue
                func_type_var_map = tu.instantiate_parameterized_function(
                    func.type_parameters, self.get_types(),
                    type_var_map=func_type_var_map, only_regular=True
                )
                if not tu.reified_args_are_valid(func.type_parameters,
                                                 func_type_var_map):
                    continue
                type_var_map.update(func_type_var_map)

            if not self._is_sigtype_compatible(func, etype, type_var_map,
                                               signature, subtype):
                continue

            # Nice to have:  add `this` explicitly as the receiver in methods
            # of current class.
            functions.append(gu.AttrReceiverInfo(None, {}, func, type_var_map))
        return functions + self._get_matching_objects(etype, subtype,
                                                      'functions',
                                                      signature=signature)

    ### Make local/global helper functions/classes ###

    @contextmanager
    def _restricted_depth_generation(self, budget: int):
        """Allow at most `budget` non-leaf levels below this point.
        """
        initial_depth = self.depth
        self.depth = max(initial_depth, cfg.limits.max_depth - budget)
        try:
            yield
        finally:
            self.depth = initial_depth

    @contextmanager
    def _isolated_generation(self, starting_namespace: NamespacePath =
    ast.GLOBAL_NAMESPACE):
        initial_inside_inline = self._inside_inline_function
        initial_namespace = self.namespace
        self._inside_inline_function = False
        self.namespace = starting_namespace
        try:
            with self.context.isolate_call_stacks():
                yield
        finally:
            self._inside_inline_function = initial_inside_inline
            self.namespace = initial_namespace

    def _gen_matching_func(self,
                           etype: tp.Type,
                           not_void: bool = False,
                           signature: bool = False
                           ) -> gu.AttrAccessInfo | None:
        """ Generate a function or a class containing a function whose return
        type is 'etype'.

        Args:
            etype: the targeted return type.
            not_void: do not create functions that return void.
            signature: etype is a signature.
        """
        required_inline_call_source = (
            None if signature else self._current_inline_source()
        )
        # Randomly choose to generate a function or a class method.
        gen_method = (
                ut.random.bool(cfg.prob.helper_functions.is_global_method) or
                # We avoid generating nested functions that we are going to use
                # as function references.
                signature
        )
        initial_namespace = self.namespace
        for f in self.inline_functions:
            for cur_namespace in initial_namespace:
                if f.name == cur_namespace:
                    gen_method = True
                    break
        # Kotlin/Native doesn't allow local functions inside inline function bodies (but JVM allows!)
        # TODO: But we can generate them globally, assuming no type_variables.
        # TODO: And with type params, we can generate global func and pass type
        if self._inside_inline_function and self.language == 'kotlin':
            gen_method = True
        # We always need global wrapper classes, as they can capture type adequately
        # and already (!) have logic to lift types
        # fun <F_J> f(x: Box<F_J> = (...)() ) requires helper function f typed as f: () -> Box<F_J>
        # But <F_J> is a local parameter, not avaliable in global scope
        # So, type lifting logic creates a global class with (free) type parameter H
        #
        # class Helper<T> {
        #   fun make(): Box<T> = TODO()
        # }
        #
        # Making f<T=F_J>: () -> Box<H> still more rigid than just f<T=Box<F_J>>: () -> T
        if (
                self.context.has_call_context(DefaultValueGeneration) and
                etype.has_type_variables()
        ):
            gen_method = True
        if not gen_method:
            # If the given type 'etype' is a type parameter, then the
            # function we want to generate should be in the current namespace,
            # so that the type parameter is accessible.
            self.namespace = ut.random.r.choices(
                population=[
                    self.namespace,  # local function
                    ast.GLOBAL_NAMESPACE,
                ],
                weights=[
                    cfg.prob.helper_functions.is_local_function,
                    cfg.prob.helper_functions.is_global_function if not etype.has_type_variables() else 0,
                ]
            )[0]
            # Defaults have no local namespace space to place helper functions
            if self.context.has_call_context(DefaultValueGeneration):
                self.namespace = ast.GLOBAL_NAMESPACE
            # Generate a function
            params = None
            if signature:
                etype, params = self._gen_ret_and_paramas_from_sig(etype)
            func = self.gen_func_decl(
                etype, params=params, not_void=not_void,
                required_inline_call_source=required_inline_call_source)
            self.namespace = initial_namespace
            func_type_var_map = {}
            if func.is_parameterized():
                func_type_var_map = tu.instantiate_parameterized_function(
                    func.type_parameters, self.get_types(),
                    only_regular=True, type_var_map={})
            msg = "Generating a method {} of type {}; TypeVarMap {}".format(
                func.name, etype, func_type_var_map)
            log(self.logger, msg)
            return gu.AttrAccessInfo(None, {}, func, func_type_var_map)
        # Generate a class containing the requested function
        # Class is not generated as local class, fine for inlining
        return self._gen_matching_class(etype, 'functions',
                                        signature=signature,
                                        required_inline_call_source=required_inline_call_source)

    def _get_matching_class(self,
                            etype: tp.Type,
                            subtype: bool,
                            attr_name: str,
                            signature: bool = False) -> gu.AttrAccessInfo | None:
        """Get a class that has an attribute of attr_name that is/return etype.

        This function essentially searches for a class that has either a field
        of a specific value or a function that return a particular value.

        Args:
            etype: the targeted type that we are searching. Functions should
                return that type.
            subtype: The type of matching attribute could be a subtype of
                `etype`.
            attr_name: 'fields' or 'functions'
            signature: etype is a signature.

        Returns:
            An AttrAccessInfo with a matched class type and attribute
            declaration (field or function).
        """
        msg = "Searching for class that contains {} of type {}"
        log(self.logger, msg.format(attr_name, etype))
        class_decls = [
            (cls, type_var_map, attr)
            for cls, type_var_map, attr in self._get_matching_class_decls(
                etype, subtype=subtype, attr_name=attr_name,
                signature=signature)
            if not isinstance(attr, ast.FunctionDeclaration) or
            tu.reified_args_are_valid(attr.type_parameters, type_var_map or {})
        ]
        if not class_decls:
            return None
        cls, type_var_map, attr = ut.random.choice(class_decls)
        func_type_var_map = {}
        is_parameterized_func = isinstance(
            attr, ast.FunctionDeclaration) and attr.is_parameterized()
        if cls.is_parameterized():
            cls_type_var_map = type_var_map

            variance_choices = (
                None
                if cls_type_var_map is None
                else gu.init_variance_choices(cls_type_var_map)
            )
            cls_type, params_map = tu.instantiate_type_constructor(
                cls.get_type(), self.get_types(),
                only_regular=True, type_var_map=type_var_map,
                enable_pecs=self.enable_pecs,
                disable_variance_functions=self.disable_variance_functions,
                variance_choices=variance_choices,
                disable_variance=variance_choices is None
            )
            msg = ("Found parameterized class {} with TypeVarMap {} and "
                   "incomplete TypeVarMap {}")
            log(self.logger, msg.format(cls.name, params_map, type_var_map))
            if is_parameterized_func:
                # Here we have found a parameterized function in a
                # parameterized class. So wee need to both instantiate
                # the type constructor and the parameterized function.
                types = tu._get_available_types(cls.get_type(),
                                                self.get_types(),
                                                True, False)
                _, type_var_map = tu._compute_type_variable_assignments(
                    cls.type_parameters + attr.type_parameters,
                    types, type_var_map=type_var_map,
                    variance_choices=variance_choices
                )
                params_map, func_type_var_map = tu.split_type_var_map(
                    type_var_map, cls.type_parameters, attr.type_parameters)
                targs = [
                    params_map[t_param]
                    for t_param in cls.type_parameters
                ]
                cls_type = cls.get_type().new(targs)
            else:
                # Here, we have a non-parameterized function in a parameterized
                # class. So we only need to instantiate the type constructor.
                cls_type, params_map = tu.instantiate_type_constructor(
                    cls.get_type(), self.get_types(),
                    only_regular=True, type_var_map=cls_type_var_map,
                    enable_pecs=self.enable_pecs,
                    variance_choices=variance_choices,
                    disable_variance=variance_choices is None
                )
        else:
            if is_parameterized_func:
                # We are in a parameterized class defined in a class that
                # is not a type constructor.
                func_type_var_map = tu.instantiate_parameterized_function(
                    attr.type_parameters, self.get_types(),
                    only_regular=True, type_var_map=type_var_map)
            cls_type, params_map = cls.get_type(), {}

        attr_msg = "Attribute {}; type: {}, TypeVarMap{}".format(
            attr_name, etype, func_type_var_map)
        msg = "Selected class {} with TypeVarMap {};" " matches {}".format(
            cls.name, params_map, attr_msg)
        log(self.logger, msg)
        return gu.AttrAccessInfo(cls_type, params_map, attr, func_type_var_map)

    def _is_sigtype_compatible(
            self, attr: gu.AttributeDeclaration, etype: tp.Type,
            type_var_map: tu.TypeVarMap, check_signature: bool, subtype: bool,
            get_attr_type: Callable[[gu.AttributeDeclaration, tu.TypeVarMap], tp.Type] =
            lambda x, y: tp.substitute_type(x.get_type(), y)
    ) -> bool:
        attr_type = get_attr_type(attr, type_var_map)
        if not check_signature:
            if subtype:
                return attr_type.is_assignable(etype)
            return attr_type == etype
        assert isinstance(attr, ast.FunctionDeclaration)
        param_types = [
            tp.substitute_type(p.get_type(), type_var_map)
            for p in attr.params
        ]
        sig = tp.ParameterizedType(
            self.bt_factory.get_function_type(len(attr.params)),
            param_types + [attr_type])
        return etype == sig

    def _is_signature_compatible(
            self, attr: gu.AttributeDeclaration, etype: tp.Type,
            check_signature: bool, subtype: bool
    ) -> tuple[bool, tu.TypeVarMap | None]:
        """
        Checks if the signature of attr is compatible with etype.
        """
        type_var_map = {}
        attr_type = attr.get_type()
        if check_signature:
            assert isinstance(attr, ast.FunctionDeclaration)
            signature_types = [
                p.get_type() for p in attr.params
            ]
            signature_types.append(attr_type)
            # The signature of the function `attr` does not match with `etype`.
            # Namely, attr does not contain the same number of parameters
            # as `etype`.
            if len(signature_types) != len(etype.type_args):
                return False, None

            for i, st in enumerate(signature_types):
                if not st.has_type_variables():
                    continue
                # Unify its component of attr with the corresponding type
                # argument of etype.
                new_tvm = tu.unify_types(
                    etype.type_args[i], st,
                    self.bt_factory
                )
                if not new_tvm:
                    return False, None
                for k, v in new_tvm.items():
                    assigned_t = type_var_map.get(k, v)
                    # The instantiation of type variable k clashes with
                    # a previous instantiation of this type variable.
                    if assigned_t != v:
                        return False, None
                type_var_map.update(new_tvm)
        else:
            # if the type of the attribute has type variables,
            # then we have to unify it with the expected type so that
            # we can instantiate the corresponding type constructor
            # accordingly
            if attr_type.has_type_variables():
                type_var_map = tu.unify_types(etype, attr_type,
                                              self.bt_factory)
        is_comb = self._is_sigtype_compatible(attr, etype, type_var_map,
                                              check_signature, subtype)
        return is_comb, type_var_map

    def _get_matching_class_decls(self,
                                  etype: tp.Type,
                                  subtype: bool,
                                  attr_name: str,
                                  signature: bool = False
                                  ) -> list[tuple[
        ast.ClassDeclaration,
        tu.TypeVarMap | None,
        gu.AttributeDeclaration
    ]]:
        """Get classes that have attributes of attr_name that are/return etype.

        Args:
            etype: the targeted type that we are searching. Functions should
                return that type.
            subtype: The type of matching attribute could be a subtype of
                `etype`.
            attr_name: 'fields' or 'functions'
            signature: etype is a signature.

        Returns:
            A list of tuples that include class declarations, TypeVarMaps for
            the attributes and the declarations of the attributes (fields or
            functions).
        """

        class_decls = []
        for c in self.context.get_classes(self.namespace).values():
            if not self._allowed_by_explicit_imports_only_in_generation_paths_checker(c):
                continue
            for attr in self._get_class_attributes(c, attr_name):
                if (
                        attr_name == 'functions' and
                        not signature and
                        not self._inline_edge_allowed(attr)):
                    continue
                attr_type = attr.get_type()
                if not attr_type:
                    continue
                if attr_type == self.bt_factory.get_void_type():
                    continue
                # Avoid recursive decls because of incomplete information.
                if attr.name == self.namespace[-1] and signature:
                    continue

                is_comb, type_var_map = self._is_signature_compatible(
                    attr, etype, signature, subtype)
                if not is_comb:
                    continue
                # Now here we keep the class and the function that match
                # the given type.
                class_decls.append((c, type_var_map, attr))
        return class_decls

    def _gen_matching_class(self,
                            etype: tp.Type,
                            attr_name: str,
                            not_void: bool = False,
                            signature: bool = False,
                            required_inline_call_source: (
                                tuple[ast.FunctionDeclaration, str | IrFunctionBodyStub] | None
                            ) = None
                            ) -> gu.AttrAccessInfo | None:
        """Generate a class that has an attribute of attr_name that is/return etype.

        Args:
            etype: the targeted type that we want to get. Functions should
                return that type.
            attr_name: 'fields' or 'functions'
            not_void: Functions of the class should not return void.
            signature: etype is a signature.
            required_inline_call_source: CallNode(ast.FunctionDeclaration, IrFunctionBodyStub) from
                _current_inline_source(). Pre-registers the edge before generating
                this function's body, so body generation can reject cycles.

        Returns:
            An AttrAccessInfo for the generated class type and attribute
            declaration (field or function).
        """

        with self._isolated_generation():
            class_name = self._gen_name('capitalize')
            type_params = None

            # Get return type, type_var_map, and flag for wildcards
            if etype.has_type_variables():
                # We have to create a class that has an attribute whose type
                # is a type parameter. The only way to achieve this is to create
                # a parameterized class, and pass the type parameter 'etype'
                # as a type argument to the corresponding type constructor.
                with self._isolated_generation(
                        starting_namespace=ast.GLOBAL_NAMESPACE + (class_name,)):
                    type_params, type_var_map, can_wildcard = \
                        self._create_type_params_from_etype(etype)
                    etype2 = tp.substitute_type(etype, type_var_map)
            else:
                type_var_map, etype2, can_wildcard = {}, etype, False

            # Create class
            if attr_name == 'functions':
                kwargs = {'fret_type': etype2} if not signature \
                    else {'signature': etype2}
            else:
                kwargs = {'field_type': etype2}
            cls = self.gen_class_decl(**kwargs, not_void=not_void,
                                      type_params=type_params,
                                      class_name=class_name,
                                      required_inline_call_source=(
                                          required_inline_call_source
                                          if attr_name == 'functions'
                                          else None
                                      ))
        # Get receiver
        if cls.is_parameterized():
            type_map = {v: k for k, v in type_var_map.items()}
            if etype2.is_primitive() and (
                    etype2.box_type() == self.bt_factory.get_void_type()):
                type_map = None

            if can_wildcard:
                variance_choices = gu.init_variance_choices(type_map)
            else:
                variance_choices = None
            cls_type, params_map = tu.instantiate_type_constructor(
                cls.get_type(),
                self.get_types(),
                type_var_map=type_map,
                enable_pecs=self.enable_pecs,
                disable_variance_functions=self.disable_variance_functions,
                variance_choices=variance_choices,
                disable_variance=variance_choices is None
            )
        else:
            cls_type, params_map = cls.get_type(), {}

        # Generate func_type_var_map
        for attr in getattr(cls, attr_name):
            if (
                    attr_name == 'functions' and
                    not signature and
                    not self._inline_edge_allowed(attr)):
                continue
            if not self._is_sigtype_compatible(attr, etype, params_map,
                                               signature, False):
                continue

            func_type_var_map = {}
            if isinstance(
                    attr, ast.FunctionDeclaration) and attr.is_parameterized():
                func_type_var_map = tu.instantiate_parameterized_function(
                    attr.type_parameters, self.get_types(), only_regular=True,
                    type_var_map=params_map)

            msg = ("Generated a class {} with an attribute {} of type {}; "
                   "ClassTypeVarMap {}, FuncTypeVarMap {}")
            log(self.logger, msg.format(cls.name, attr_name, etype,
                                        params_map, func_type_var_map))
            return gu.AttrAccessInfo(cls_type, params_map, attr,
                                     func_type_var_map)
        return None

    # Where

    def _create_type_params_from_etype(
            self, etype: tp.Type
    ) -> tuple[list[tp.TypeParameter], tu.TypeVarMap, bool] | list[tp.TypeParameter]:
        """Generate type parameters for a type.

        Returns:
            * A list of type parameters.
            * A TypeVarMap for the type parameters.
            * A boolean to declare if we can use wildcards.
        """
        if not etype.has_type_variables():
            return []

        if isinstance(etype, tp.TypeParameter):
            type_params = self.gen_type_params(
                count=1, with_variance=self.language in ['kotlin', 'scala'])
            type_params[0].bound = etype.get_bound_rec(self.bt_factory)
            type_params[0].variance = tp.Invariant
            return type_params, {etype: type_params[0]}, True

        # the given type is parameterized
        assert isinstance(etype, (tp.ParameterizedType, tp.WildCardType))
        type_vars = etype.get_type_variables(self.bt_factory)
        type_params = self.gen_type_params(
            len(type_vars), with_variance=self.language in ['kotlin', 'scala'])
        type_var_map = {}
        available_type_params = list(type_params)
        can_wildcard = True
        for type_var, bounds in type_vars.items():
            # The given type 'etype' has type variables.
            # So, it's not safe to instantiate these type variables with
            # wildcard types. In this way we prevent errors like the following.
            #
            # class A<T> {
            #   B<T> foo();
            # }
            # A<? extends Number> x = new A<>();
            # B<Number> = x.foo(); // error: incompatible types
            # TODO: We may support this case in the future.
            can_wildcard = False
            bounds = list(bounds)
            type_param = ut.random.choice(available_type_params)
            available_type_params.remove(type_param)
            if bounds != [None]:
                type_param.bound = functools.reduce(
                    lambda acc, t: t if t.is_subtype(acc) else acc,
                    filter(lambda t: t is not None, bounds), bounds[0])
            else:
                type_param.bound = None
            type_param.variance = tp.Invariant
            type_var_map[type_var] = type_param
        return type_params, type_var_map, can_wildcard

    def _record_escalation(
            self, call_stack_semantic: tuple[CallContext, ...],
            call_stack_debugger: tuple[str, ...],
            escalated_param_inlining_scope: str | None = None,
            escalated_details: str | None = None
    ) -> None:
        escalation_log: EscalationLog = {}
        if escalated_param_inlining_scope is not None:
            escalation_log["escalated_param_inlining_scope"] = escalated_param_inlining_scope
        if escalated_details is not None:
            escalation_log["escalated_details"] = escalated_details
        escalation_log.update({
            "call_stack_semantic": [str(frame) for frame in call_stack_semantic],
            "call_stack_debugger": call_stack_debugger
        })
        self.escalations.append(escalation_log)
