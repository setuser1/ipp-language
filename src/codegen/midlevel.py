"""Mid-level LLVM IR lowering.

This stage follows higher.front.lower_to_ir(). higher.py owns the semantic
prepass, library/import metadata, dependency scanning, LLVM module/symbol
creation, and the AST-to-description handoff.

midlevel.py owns function setup and statement/control-flow lowering. The
shared context, errors, and expression/type lowering live in
lowering_optimizer.py; this module composes them and re-exports the public
names so existing callers and tests are unaffected.
"""

from llvmlite import binding, ir

import higher
import parser
from lowering_optimizer import (
    FunctionLoweringContext,
    LoweringContext,
    LoweringOptimizerMixin,
    MidLevelLoweringError,
    UnsupportedMidLevelLoweringError,
)

__all__ = [
    'FunctionLoweringContext',
    'LoweringContext',
    'MidLevelLowerer',
    'MidLevelLoweringError',
    'UnsupportedMidLevelLoweringError',
]


class MidLevelLowerer(LoweringOptimizerMixin):
    """Set up LLVM function bodies using declarations from higher.IRModule."""

    def __init__(self, ir_module):
        if not hasattr(ir_module, "module") or not hasattr(ir_module, "functions"):
            raise TypeError("ir_module must provide module and functions")
        self.ir_module = ir_module
        self.contexts = {}

    def lower_function(self, function_node):
        """Create entry-block setup for one parser.Function declaration."""
        if not isinstance(function_node, parser.Function):
            raise TypeError("function_node must be a parser.Function")

        function = self.ir_module.functions.get(function_node.name)
        if function is None:
            raise MidLevelLoweringError(
                f"function '{function_node.name}' is not declared in the LLVM module"
            )

        if not isinstance(function_node.body, parser.Compound):
            raise UnsupportedMidLevelLoweringError(
                f"function '{function_node.name}' does not have a compound body"
            )

        normalized_params = [
            higher.front._normalize_parameter(parameter)
            for parameter in function_node.params
        ]
        parameter_names = [name for _, name in normalized_params]
        duplicate_names = {
            name for name in parameter_names if parameter_names.count(name) > 1
        }
        if duplicate_names:
            duplicate = sorted(duplicate_names)[0]
            raise MidLevelLoweringError(
                f"duplicate parameter name '{duplicate}' in function "
                f"'{function_node.name}'"
            )

        if len(function_node.params) != len(function.args):
            raise MidLevelLoweringError(
                f"parameter count mismatch for function '{function_node.name}'"
            )

        registered_names = [argument.name for argument in function.args]
        if registered_names != parameter_names:
            raise MidLevelLoweringError(
                f"parameter name mismatch for function '{function_node.name}'"
            )

        return_type = " ".join(function_node.ret_type.split())
        try:
            expected_return_type = higher.front._llvm_type(return_type)
        except ValueError as exc:
            raise MidLevelLoweringError(
                f"unsupported return type '{return_type}' for function "
                f"'{function_node.name}'"
            ) from exc
        if str(function.function_type.return_type) != str(expected_return_type):
            raise MidLevelLoweringError(
                f"return type mismatch for function '{function_node.name}'"
            )

        for (parameter_type, parameter_name), argument in zip(
            normalized_params,
            function.args,
        ):
            try:
                expected_parameter_type = higher.front._llvm_type(parameter_type)
            except ValueError as exc:
                raise MidLevelLoweringError(
                    f"unsupported parameter type '{parameter_type}' for "
                    f"'{parameter_name}' in function '{function_node.name}'"
                ) from exc
            if str(argument.type) != str(expected_parameter_type):
                raise MidLevelLoweringError(
                    f"parameter type mismatch for '{parameter_name}' in "
                    f"function '{function_node.name}'"
                )

        if not function_node.body.stmts and return_type != "void":
            raise MidLevelLoweringError(
                f"function '{function_node.name}' has an empty non-void body"
            )

        if function.blocks:
            raise MidLevelLoweringError(
                f"function '{function_node.name}' already has an entry block"
            )

        entry = function.append_basic_block("entry")
        builder = ir.IRBuilder(entry)
        context = FunctionLoweringContext(
            module=self.ir_module.module,
            function=function,
            builder=builder,
            return_type=expected_return_type,
            return_unsigned=self._is_unsigned_type(return_type),
            scope_stack=[{}],
        )

        for argument, (_, parameter_name) in zip(function.args, normalized_params):
            slot = self._allocate_local(
                function,
                argument.type,
                f"{parameter_name}.addr",
                builder,
            )
            builder.store(argument, slot)
            context.locals[parameter_name] = slot
            context.scope_stack[0][parameter_name] = None

        context.unsigned_locals = {
            parameter_name: self._is_unsigned_type(parameter_type)
            for parameter_type, parameter_name in normalized_params
        }
        context.pointer_targets = {
            parameter_name: self._pointee_type(parameter_type)
            for parameter_type, parameter_name in normalized_params
            if self._pointee_type(parameter_type) is not None
        }

        for statement in function_node.body.stmts:
            if builder.block.is_terminated:
                break
            self._lower_statement(statement, context)

        if not builder.block.is_terminated:
            if isinstance(expected_return_type, ir.VoidType):
                builder.ret_void()
            else:
                raise MidLevelLoweringError(
                    f"function '{function_node.name}' can reach its end without "
                    "returning a value"
                )

        self.verify_module()
        self.contexts[function_node.name] = context
        return context
    def _lower_statement(self, node, context):
        if context.builder.block.is_terminated:
            return

        if isinstance(node, parser.Compound):
            self._push_scope(context)
            try:
                for statement in node.stmts:
                    if context.builder.block.is_terminated:
                        break
                    self._lower_statement(statement, context)
            finally:
                self._pop_scope(context)
            return

        if isinstance(node, parser.Declaration):
            self._lower_declaration(node, context)
            return

        if isinstance(node, parser.Return):
            self._lower_return(node, context)
            return

        if isinstance(node, parser.If):
            self._lower_if(node, context)
            return

        if isinstance(node, parser.While):
            self._lower_while(node, context)
            return

        if isinstance(node, parser.Do):
            self._lower_do(node, context)
            return

        if isinstance(node, parser.For):
            self._lower_for(node, context)
            return

        if isinstance(node, parser.Switch):
            self._lower_switch(node, context)
            return

        if isinstance(node, parser.Break):
            if not context.break_targets:
                raise MidLevelLoweringError("'break' is not inside a loop or switch")
            context.builder.branch(context.break_targets[-1])
            return

        if isinstance(node, parser.Continue):
            if not context.continue_targets:
                raise MidLevelLoweringError("'continue' is not inside a loop")
            context.builder.branch(context.continue_targets[-1])
            return

        if isinstance(node, parser.ExprStmt):
            if node.expr is not None:
                self._lower_expression(node.expr, context)
            return

        if isinstance(node, (parser.Assignment, parser.Binary, parser.Unary, parser.Call)):
            self._lower_expression(node, context)
            return

        raise UnsupportedMidLevelLoweringError(
            f"unsupported statement node '{type(node).__name__}'"
        )

    def _lower_declaration(self, node, context):
        if "(func prototype)" in node.var_type:
            raise UnsupportedMidLevelLoweringError(
                f"local function prototype '{node.name}' is not supported"
            )
        if node.array_size is not None or node.dimensions:
            raise UnsupportedMidLevelLoweringError(
                f"array declaration '{node.name}' is not supported"
            )
        if node.name in context.scope_stack[-1]:
            raise MidLevelLoweringError(
                f"duplicate local declaration '{node.name}' in the same scope"
            )
        try:
            value_type = higher.front._llvm_type(node.var_type)
        except ValueError as exc:
            raise MidLevelLoweringError(
                f"unsupported local type '{node.var_type}' for '{node.name}'"
            ) from exc
        if isinstance(value_type, ir.VoidType):
            raise MidLevelLoweringError(
                f"local variable '{node.name}' cannot have type void"
            )

        slot = self._allocate_local(
            context.function,
            value_type,
            f"{node.name}.addr",
            context.builder,
        )
        previous = self._current_binding(node.name, context)
        context.scope_stack[-1][node.name] = previous
        context.locals[node.name] = slot
        context.unsigned_locals[node.name] = self._is_unsigned_type(node.var_type)
        pointee_type = self._pointee_type(node.var_type)
        if pointee_type is None:
            context.pointer_targets.pop(node.name, None)
        else:
            context.pointer_targets[node.name] = pointee_type

        if node.initializer is not None:
            value = self._lower_expression(node.initializer, context)
            value = self._cast_value(
                value,
                value_type,
                self._expression_is_unsigned(node.initializer, context),
                context.builder,
                context.unsigned_locals[node.name],
            )
            context.builder.store(value, slot)

    def _lower_return(self, node, context):
        builder = context.builder
        if isinstance(context.return_type, ir.VoidType):
            if node.expr is not None:
                raise MidLevelLoweringError(
                    "void function cannot return a value"
                )
            builder.ret_void()
            return
        if node.expr is None:
            raise MidLevelLoweringError(
                "non-void function must return a value"
            )
        value = self._lower_expression(node.expr, context)
        value = self._cast_value(
            value,
            context.return_type,
            self._expression_is_unsigned(node.expr, context),
            builder,
            context.return_unsigned,
        )
        builder.ret(value)

    def _lower_if(self, node, context):
        builder = context.builder
        condition = self._to_bool(
            self._lower_expression(node.cond, context),
            builder,
        )
        then_block = context.function.append_basic_block("if.then")
        else_block = context.function.append_basic_block("if.else")
        end_block = context.function.append_basic_block("if.end")
        builder.cbranch(condition, then_block, else_block)

        builder.position_at_end(then_block)
        self._lower_statement(node.then_branch, context)
        then_terminated = builder.block.is_terminated
        if not then_terminated:
            builder.branch(end_block)

        builder.position_at_end(else_block)
        if node.else_branch is not None:
            self._lower_statement(node.else_branch, context)
        else_terminated = builder.block.is_terminated
        if not else_terminated:
            builder.branch(end_block)

        builder.position_at_end(end_block)
        if then_terminated and else_terminated:
            builder.unreachable()

    def _lower_while(self, node, context):
        builder = context.builder
        condition_block = context.function.append_basic_block("while.cond")
        body_block = context.function.append_basic_block("while.body")
        end_block = context.function.append_basic_block("while.end")
        builder.branch(condition_block)

        builder.position_at_end(condition_block)
        condition = self._to_bool(
            self._lower_expression(node.cond, context),
            builder,
        )
        builder.cbranch(condition, body_block, end_block)

        context.break_targets.append(end_block)
        context.continue_targets.append(condition_block)
        try:
            builder.position_at_end(body_block)
            self._lower_statement(node.body, context)
            if not builder.block.is_terminated:
                builder.branch(condition_block)
        finally:
            context.continue_targets.pop()
            context.break_targets.pop()
        builder.position_at_end(end_block)

    def _lower_do(self, node, context):
        builder = context.builder
        body_block = context.function.append_basic_block("do.body")
        condition_block = context.function.append_basic_block("do.cond")
        end_block = context.function.append_basic_block("do.end")
        builder.branch(body_block)

        context.break_targets.append(end_block)
        context.continue_targets.append(condition_block)
        try:
            builder.position_at_end(body_block)
            self._lower_statement(node.body, context)
            if not builder.block.is_terminated:
                builder.branch(condition_block)

            builder.position_at_end(condition_block)
            condition = self._to_bool(
                self._lower_expression(node.cond, context),
                builder,
            )
            builder.cbranch(condition, body_block, end_block)
        finally:
            context.continue_targets.pop()
            context.break_targets.pop()
        builder.position_at_end(end_block)

    def _lower_for(self, node, context):
        self._push_scope(context)
        try:
            if node.init is not None:
                self._lower_statement_sequence(node.init, context)
            if context.builder.block.is_terminated:
                return

            builder = context.builder
            condition_block = context.function.append_basic_block("for.cond")
            body_block = context.function.append_basic_block("for.body")
            increment_block = context.function.append_basic_block("for.inc")
            end_block = context.function.append_basic_block("for.end")
            builder.branch(condition_block)

            builder.position_at_end(condition_block)
            if node.cond is None:
                builder.branch(body_block)
            else:
                condition = self._to_bool(
                    self._lower_expression(node.cond, context),
                    builder,
                )
                builder.cbranch(condition, body_block, end_block)

            context.break_targets.append(end_block)
            context.continue_targets.append(increment_block)
            try:
                builder.position_at_end(body_block)
                self._lower_statement(node.body, context)
                if not builder.block.is_terminated:
                    builder.branch(increment_block)

                builder.position_at_end(increment_block)
                if node.post is not None:
                    self._lower_statement_sequence(node.post, context)
                if not builder.block.is_terminated:
                    builder.branch(condition_block)
            finally:
                context.continue_targets.pop()
                context.break_targets.pop()
            builder.position_at_end(end_block)
        finally:
            self._pop_scope(context)

    def _lower_statement_sequence(self, node, context):
        statements = node.stmts if isinstance(node, parser.Compound) else [node]
        for statement in statements:
            if context.builder.block.is_terminated:
                break
            self._lower_statement(statement, context)

    @staticmethod
    def _allocate_local(function, value_type, name, builder):
        entry = function.entry_basic_block
        current_block = builder.block
        entry_builder = ir.IRBuilder(entry)
        entry_builder.position_at_start(entry)
        slot = entry_builder.alloca(value_type, name=name)
        builder.position_at_end(current_block)
        return slot

    def _lower_switch(self, node, context):
        builder = context.builder
        switch_value = self._lower_expression(node.expr, context)
        if not isinstance(switch_value.type, ir.IntType):
            raise MidLevelLoweringError("switch expression must have integer type")
        end_block = context.function.append_basic_block("switch.end")
        case_blocks = [
            context.function.append_basic_block(f"switch.case.{index}")
            for index in range(len(node.cases))
        ]
        default_block = end_block
        switch_instruction = builder.switch(switch_value, end_block)
        seen_values = set()
        seen_default = False

        for (case_value, _), block in zip(node.cases, case_blocks):
            if case_value is None:
                if seen_default:
                    raise MidLevelLoweringError("switch has more than one default case")
                seen_default = True
                default_block = block
                continue
            value = self._lower_expression(case_value, context)
            if not isinstance(value, ir.Constant) or not isinstance(value.type, ir.IntType):
                raise MidLevelLoweringError("switch case value must be an integer constant")
            value = self._cast_value(
                value,
                switch_value.type,
                self._expression_is_unsigned(case_value, context),
                builder,
            )
            if value.constant in seen_values:
                raise MidLevelLoweringError(
                    f"duplicate switch case value '{value.constant}'"
                )
            seen_values.add(value.constant)
            switch_instruction.add_case(value, block)
        switch_instruction.default = default_block

        context.break_targets.append(end_block)
        try:
            for index, ((_, body), block) in enumerate(zip(node.cases, case_blocks)):
                builder.position_at_end(block)
                self._lower_statement(body, context)
                if not builder.block.is_terminated:
                    next_block = (
                        case_blocks[index + 1]
                        if index + 1 < len(case_blocks)
                        else end_block
                    )
                    builder.branch(next_block)
        finally:
            context.break_targets.pop()
        builder.position_at_end(end_block)

    @staticmethod
    def _push_scope(context):
        context.scope_stack.append({})

    @staticmethod
    def _current_binding(name, context):
        if name not in context.locals:
            return None
        return (
            context.locals[name],
            context.unsigned_locals.get(name, False),
            context.pointer_targets.get(name),
        )

    @staticmethod
    def _pop_scope(context):
        scope = context.scope_stack.pop()
        for name, previous in reversed(list(scope.items())):
            if previous is None:
                context.locals.pop(name, None)
                context.unsigned_locals.pop(name, None)
                context.pointer_targets.pop(name, None)
            else:
                (
                    context.locals[name],
                    context.unsigned_locals[name],
                    pointer_target,
                ) = previous
                if pointer_target is None:
                    context.pointer_targets.pop(name, None)
                else:
                    context.pointer_targets[name] = pointer_target

    def verify_module(self):
        """Parse and verify the current LLVM module, reporting verifier diagnostics."""
        try:
            binding.parse_assembly(str(self.ir_module.module)).verify()
        except (RuntimeError, ValueError) as exc:
            raise MidLevelLoweringError(
                f"LLVM module verification failed: {exc}"
            ) from exc

    def lower_expression(self, node, context):
        """Lower a scalar expression to an LLVM value."""
        if not isinstance(context, FunctionLoweringContext):
            raise TypeError("context must be a FunctionLoweringContext")
        if context.builder.block.is_terminated:
            raise MidLevelLoweringError(
                "cannot lower an expression after a block terminator"
            )
        return self._lower_expression(node, context)

# TODO(midlevel): Add aggregate/string operations, sizeof with target layout,
# indexed access, indirect/variadic calls, and remaining C conversion rules.
#
