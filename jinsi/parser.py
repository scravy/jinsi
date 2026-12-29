from __future__ import annotations

import re
from datetime import date, datetime
from decimal import Decimal
from inspect import getattr_static

import yaml

from .exceptions import MalformedEachError, MalformedNameError, NoParseError, NoSuchFunctionError
from .expressions import parse_expression
from .functions import Functions
from .nodes import *
from .util import merge


# noinspection PyMethodMayBeStatic
class Parser:

    def __init__(self):
        self.name_regex = "^[a-z]([_-]?[a-z0-9])*$"
        self.path = []

    def check_name(self, name):
        if not re.match(self.name_regex, name):
            raise MalformedNameError(name=name, expected=self.name_regex)

    def parse_node(self, obj: Value, parent: Node) -> Node:
        if isinstance(obj, list):
            return self.parse_sequence(obj, parent)
        if isinstance(obj, str):
            return self.parse_format(obj, parent)
        if isinstance(obj, (type(None), bool, int, float, Decimal, date, datetime)):
            return self.parse_constant(obj, parent)
        if '::include' in obj:
            includes = obj['::include']
            if isinstance(includes, str):
                includes = [includes]
            if not isinstance(includes, list):
                raise NoParseError()
            del obj['::include']
            docs = [obj]
            for include in includes:
                with open(include) as f:
                    docs.append(yaml.safe_load(f))
            obj = merge(*docs)
        key_set = set(obj.keys())
        if '::let' in obj:
            return self.parse_let(obj, parent)
        if '::else' in obj:
            return self.parse_else(obj, parent)
        if key_set == {'::all'}:
            return self.parse_all(obj['::all'], parent)
        if key_set == {'::any'}:
            return self.parse_any(obj['::any'], parent)
        if key_set == {'::when', '::then'} or key_set == {'::when', '::then', '::else'}:
            return self.parse_conditional(obj, parent)
        if key_set == {'::case'}:
            return self.parse_case(obj['::case'], parent)
        if len(key_set) == 1 and next(iter(key_set)).startswith('::match '):
            k = next(iter(key_set))
            return self.parse_match(k, obj[k], parent)
        for keyword in ('::all', '::any', '::when', '::then', '::case'):
            if keyword in key_set:
                raise NoParseError()
        nodes = []
        remaining = {}
        explicit = []
        for key, value in obj.items():
            if key in ('::merge', '::merge_') and remaining:
                explicit.append(len(nodes))
                nodes.append(self.parse_object(remaining, parent))
                remaining = {}
            if key == '::ignore':
                continue
            elif key == '::verbatim':
                nodes.append(self.parse_constant(value, parent))
            elif '::get' in obj:
                nodes.append(parse_expression(obj['::get'], parent))
            elif key.startswith("::call"):
                nodes.append(self.parse_application(key, value, parent))
            elif key.startswith("::each"):
                nodes.append(self.parse_each(key, value, parent))
            elif len(key) > 2 and key[:2] == "::":
                if key not in {"::get", "::call", "::each", "::format"}:
                    nodes.append(self.parse_function_application(key, value, parent))
            else:
                remaining[key] = value

        if not remaining and len(nodes) == 1:
            return nodes[0]
        if not nodes:
            return self.parse_object(remaining, parent)
        if remaining:
            explicit.append(len(nodes))
            nodes.append(self.parse_object(remaining, parent))

        def merge_members(*values):
            result = Functions.merge(*values)
            # Explicit keys used to be merged last. Keep their precedence
            # without moving them past the directive.
            for index in explicit:
                result.update(values[index])
            return result

        merge_node = FunctionApplication(parent, function=merge_members)
        for node in nodes:
            node.parent = merge_node
        merge_node.args = nodes
        return merge_node

    def parse_constant(self, obj, parent: Node) -> Node:
        return Constant(parent, obj)

    def parse_let(self, obj: Value, parent: Node) -> Node:
        node = Let(parent)
        remainder = {}
        if not isinstance(obj, dict):
            raise NoParseError()
        for key, value in obj.items():
            if key == '::let':
                for var_key, var_value in value.items():
                    if var_key[:1] == "$":
                        var_key = var_key[1:]
                        self.check_name(var_key)
                        node.env[var_key] = self.parse_node(var_value, node)
                    else:
                        self.check_name(var_key)
                        node.let[var_key] = self.parse_node(var_value, node)
                continue
            remainder[key] = value
        node.body = self.parse_node(remainder, node)
        return node

    def parse_conditional(self, obj, parent: Node) -> Node:
        node = When(parent)
        if isinstance(obj['::when'], str):
            obj['::when'] = {'::get': obj['::when']}
        node.when = self.parse_node(obj['::when'], node)
        node.then = self.parse_node(obj['::then'], node)
        if '::else' in obj:
            node.else_ = self.parse_node(obj['::else'], parent)
        return node

    def parse_all(self, obj, parent: Node) -> Node:
        if not isinstance(obj, list):
            raise NoParseError()
        node = All(parent)
        for item in obj:
            node.nodes.append(self.parse_node(item, node))
        return node

    def parse_any(self, obj, parent: Node) -> Node:
        if not isinstance(obj, list):
            raise NoParseError()
        node = Any(parent)
        for item in obj:
            node.nodes.append(self.parse_node(item, node))
        return node

    def parse_case(self, obj, parent: Node) -> Node:
        if not isinstance(obj, dict):
            raise NoParseError()
        node = Case(parent)
        for k, v in obj.items():
            if k == '_' or k == '...':
                condition = Constant(node, True)
            else:
                condition = parse_expression(k, node)
            action = self.parse_node(v, node)
            node.cases.append((condition, action))
        return node

    def parse_match(self, match_decl: str, obj, parent: Node) -> Node:
        _, expr = match_decl.split(' ', maxsplit=1)
        if not isinstance(obj, dict):
            raise NoParseError()
        condition = parse_expression(expr, parent)
        node = Match(condition, parent)
        node.values = {k: self.parse_node(v, node) for k, v in obj.items()}
        return node

    def parse_else(self, obj: Value, parent: Node) -> Node:
        node = Else(parent)
        remainder = {}
        for key, value in obj.items():
            if key == '::else':
                node.otherwise = self.parse_node(value, node)
                continue
            remainder[key] = value
        node.body = self.parse_node(remainder, node)
        return node

    def parse_object(self, obj, parent: Node) -> Node:
        node = Object(parent)
        for key, value in obj.items():
            node.children[key] = self.parse_node(value, node)
        return node

    def parse_sequence(self, obj, parent: Node) -> Node:
        seq = Sequence(parent)
        for item in obj:
            seq.elements.append(self.parse_node(item, seq))
        return seq

    def parse_function_application(self, key: str, args, parent: Node) -> Node:
        name = key[2:]
        if name[-1:] == "_":
            name = name[:-1]
        try:
            if not isinstance(getattr_static(Functions, name), staticmethod):
                raise NoSuchFunctionError(name)
        except AttributeError:
            raise NoSuchFunctionError(name)
        func = getattr(Functions, name)
        app = FunctionApplication(parent, func)
        if isinstance(args, list):
            for arg in args:
                app.args.append(self.parse_node(arg, app))
        else:
            if isinstance(args, str):
                app.args.append(self.parse_format(args, app))
            else:
                app.args.append(self.parse_node(args, app))
        return app

    def parse_application(self, key: str, value, parent: Node) -> Node:
        if key == "::call" and isinstance(value, str):
            name = value
        else:
            try:
                _, name = key.split(" ")
            except ValueError:
                name = ""
        self.check_name(name)
        app = Application(parent, name)
        if isinstance(value, list):
            app.kwargs[""] = self.parse_sequence(value, app)
        elif isinstance(value, dict):
            for arg_key, arg_value in value.items():
                if arg_key[:1] == "$":
                    arg_key = arg_key[1:]
                app.kwargs[arg_key] = self.parse_node(arg_value, app)
        return app

    def parse_each(self, key: str, value, parent: Node) -> Node:
        try:
            _, source, as_, target = key.split(" ")
            if as_ != "as":
                raise MalformedEachError()
        except ValueError:
            raise MalformedEachError()
        each = Each(parent, source, target)
        each.body = self.parse_node(value, each)
        return each

    def parse_format(self, value, parent: Node) -> Node:
        return Format(parent, value)
