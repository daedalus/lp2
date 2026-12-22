from __future__ import annotations

from lp2.ast.lean4_ast import *
from lp2.parser.lean_lexer import LeanLexer, Token

PRECEDENCE = {
    "PIPEOP": 0,
    "IFF": 0,
    "RARROW": 1,
    "COLON": 2,
    "PIPEPIPE": 2,
    "AMPAMP": 3,
    "TIMES": 3,
    "AMP": 3,
    "EQ": 4,
    "DEQ": 4,
    "LT": 4,
    "GT": 4,
    "LE": 4,
    "GE": 4,
    "NE": 4,
    "ELEM": 4,
    "NOTIN": 4,
    "PIPEPIPEPIPE": 5,
    "HATHATHAT": 6,
    "AMPAMPAMP": 7,
    "DOUBLECOLON": 7,
    "LTLT": 7,
    "GTGT": 7,
    "BIND": 7,
    "IMG": 7,
    "BACKSLASH": 7,
    "SQCAP": 7,
    "PLUS": 8,
    "PLUSPLUS": 8,
    "MINUS": 8,
    "STAR": 9,
    "SLASH": 9,
    "PERCENT": 9,
    "LTLTLT": 10,
    "GTGTGT": 10,
    "HAT": 11,
    "BANG": 12,
}


BINARY_OPS = {
    "PLUS": "+",
    "MINUS": "-",
    "STAR": "*",
    "TIMES": "×",
    "SLASH": "/",
    "PERCENT": "%",
    "EQ": "=",
    "DEQ": "==",
    "LT": "<",
    "GT": ">",
    "LE": "≤",
    "GE": "≥",
    "NE": "≠",
    "DOUBLECOLON": "::",
    "PLUSPLUS": "++",
    "AMP": "&&",
    "AMPAMP": "&&",
    "AMPAMPAMP": "&&&",
    "PIPEPIPE": "||",
    "PIPEPIPEPIPE": "|||",
    "LTLT": "<<",
    "GTGT": ">>",
    "LTLTLT": "<<<",
    "GTGTGT": ">>>",
    "BIND": ">>=",
    "HAT": "^",
    "HATHATHAT": "^^^",
    "NOTIN": "∉",
    "RARROW": "→",
    "IFF": "↔",
    "PIPEOP": "|>",
    "IMG": "''",
    "BACKSLASH": "\\",
    "SQCAP": "⊓",
    "ELEM": "∈",
}


class LeanParser:
    def __init__(self, source: str):
        self.lexer = LeanLexer(source)
        self.tokens = self.lexer.tokens
        self.pos = 0
        # Lean is whitespace-sensitive: a token that starts a line at or left
        # of this column ends the current expression (see `_at_stop`).
        self._stop_col = 1
        # Names standing for the `·` arguments of each open parenthesis
        self._cdots: list[list[str]] = []
        # Commands that could not be parsed, as "line N: reason".  Their source
        # is kept in the tree as `LeanRaw` nodes.
        self.skipped: list[str] = []

    def _peek(self, offset: int = 0) -> Token:
        idx = self.pos + offset
        if idx >= len(self.tokens):
            return Token(kind="EOF", value=None, pos=-1, line=-1, col=-1)
        return self.tokens[idx]

    def _advance(self) -> Token:
        if self.pos >= len(self.tokens):
            return Token(kind="EOF", value=None, pos=-1, line=-1, col=-1)
        t = self.tokens[self.pos]
        self.pos += 1
        return t

    def _expect(self, kind: str, value: str | None = None) -> Token:
        t = self._peek()
        if t.kind != kind or (value is not None and t.value != value):
            raise SyntaxError(
                f"Expected {kind}({value}), got {t.kind}({t.value}) at line {t.line}, col {t.col}"
            )
        return self._advance()

    def _maybe(self, kind: str, value: str | None = None) -> bool:
        t = self._peek()
        if t.kind == kind and (value is None or t.value == value):
            self._advance()
            return True
        return False

    def _starts_line(self, idx: int | None = None) -> bool:
        idx = self.pos if idx is None else idx
        if idx >= len(self.tokens) or idx <= 0:
            return idx == 0
        return self.tokens[idx - 1].line < self.tokens[idx].line

    def _at_stop(self) -> bool:
        """True if the next token begins a line at or left of the stop column."""
        tok = self._peek()
        return tok.kind != "EOF" and self._starts_line() and tok.col <= self._stop_col

    def _with_stop_col(self, col: int, fn):  # noqa: ANN001
        saved = self._stop_col
        self._stop_col = col
        try:
            return fn()
        finally:
            self._stop_col = saved

    def _adjacent_to_prev(self) -> bool:
        """True if the next token directly follows the previous one (no space)."""
        tok = self._peek()
        if tok.pos <= 0 or self.pos == 0:
            return False
        return not self.lexer.source[tok.pos - 1].isspace()

    def _parse_dotted_name(self) -> str:
        name = self._expect("ID").value
        while self._peek().kind == "DOT" and self._peek(1).kind == "ID":
            self._advance()
            name += "." + self._advance().value
        return name

    def _skip_to(self, kinds: set[str]):
        while self._peek().kind not in kinds and self._peek().kind != "EOF":
            self._advance()

    # ---- Shared top-level command dispatch ----

    _MODULE_DISPATCH = {
        "OPEN": "_parse_open",
        "DEF": "_parse_def",
        "THEOREM": "_parse_def",
        "LEMMA": "_parse_def",
        "INDUCTIVE": "_parse_inductive",
        "STRUCTURE": "_parse_structure",
        "CLASS": "_parse_class",
        "INSTANCE": "_parse_instance",
        "AXIOM": "_parse_axiom",
        "EXAMPLE": "_parse_example",
        "NAMESPACE": "_parse_namespace",
        "SECTION": "_parse_section",
        "VARIABLE": "_parse_variable",
    }

    def _skip_attributes_and_visibility(self):
        """Skip @[attr] blocks and public/private/protected modifiers before a command."""
        while True:
            if self._peek().kind == "AT":
                self._advance()  # consume @
                if self._peek().kind == "LBRACK":
                    self._advance()  # consume [
                    depth = 1
                    while depth > 0 and self._peek().kind != "EOF":
                        if self._peek().kind == "LBRACK":
                            depth += 1
                        elif self._peek().kind == "RBRACK":
                            depth -= 1
                        self._advance()
                continue
            if self._peek().kind in (
                "PUBLIC",
                "PRIVATE",
                "PROTECTED",
                "NONCOMPUTABLE",
            ):
                self._advance()
                continue
            if self._peek().value in ("noncomputable", "unsafe"):
                self._advance()
                continue
            break

    def _parse_cmd(self) -> LeanCommand | None:
        """Parse a single top-level command, or return None if no command is recognized.

        Shared by parse_module, _parse_section, and _parse_namespace.
        On a syntax error the position is restored, the command is skipped
        (see `_recover`) and a `LeanRaw` node holding its source is returned,
        so later commands are still parsed and nothing is dropped silently.
        """
        start = self.pos
        self._skip_attributes_and_visibility()
        local = False
        if self._peek().kind == "LOCAL":
            local = True
            self._advance()
        kind = self._peek().kind
        handler = self._MODULE_DISPATCH.get(kind)
        if kind in ("PARTIAL", "MUTUAL") and self._peek().value in (
            "partial",
            "mutual",
        ):
            handler = "_parse_def"
        if handler is None and kind not in ("HASH_EVAL", "HASH_CHECK"):
            self.pos = start
            return None
        # `private def` starts at `private`, so that is where its layout begins
        cmd_col = self.tokens[start].col
        saved = self._stop_col
        self._stop_col = cmd_col
        try:
            if handler is not None:
                cmd = getattr(self, handler)()
            else:
                self._advance()
                cmd = LeanExample(expr=self._parse_expr())
            if not self._at_command_boundary(cmd_col):
                raise SyntaxError(
                    f"Unexpected token {self._peek().kind}({self._peek().value})"
                    f" at line {self._peek().line}, col {self._peek().col}"
                )
        except (SyntaxError, IndexError, RuntimeError) as e:
            self.pos = start
            return self._recover(cmd_col, str(e))
        finally:
            self._stop_col = saved
        if local and isinstance(cmd, LeanInstance):
            cmd.is_local = True
        modifiers = self.tokens[start : start + self._modifier_count(start)]
        if isinstance(cmd, LeanDef):
            cmd.is_private = any(t.kind == "PRIVATE" for t in modifiers)
        return cmd

    def _modifier_count(self, start: int) -> int:
        """The number of tokens in the attributes and modifiers at *start*."""
        save = self.pos
        self.pos = start
        self._skip_attributes_and_visibility()
        count = self.pos - start
        self.pos = save
        return count

    def _at_command_boundary(self, cmd_col: int) -> bool:
        tok = self._peek()
        if tok.kind == "EOF" or tok.value == "end":
            return True
        if self._is_command_start():
            return True
        return self._starts_line() and tok.col <= cmd_col

    def _recover(self, cmd_col: int | None = None, reason: str = "") -> LeanRaw:
        """Skip an unparsable command and return its source as a `LeanRaw`."""
        if cmd_col is None:
            cmd_col = self._peek().col
        start_tok = self._peek()
        self._advance()
        while self._peek().kind != "EOF":
            if self._starts_line() and (
                self._peek().col <= cmd_col or self._is_command_start()
            ):
                break
            self._advance()
        end = self._peek().pos if self._peek().kind != "EOF" else len(self.lexer.source)
        text = self.lexer.source[start_tok.pos : end].rstrip()
        if not reason:
            reason = f"unsupported syntax {start_tok.value!r}"
        self.skipped.append(f"line {start_tok.line}: {reason}")
        return LeanRaw(text=text)

    def _parse_import(self) -> list[str]:
        self._expect("IMPORT")
        names = [self._parse_dotted_name()]
        while self._peek().kind == "ID" and not self._starts_line():
            names.append(self._parse_dotted_name())
        return names

    def parse_module(self) -> LeanModule:
        imports: list[str] = []
        body: list[LeanNode] = []
        # skip optional `module` header
        if self._peek().value == "module":
            self._advance()
        while self._peek().kind != "EOF":
            if self._peek().kind == "IMPORT":
                start = self.pos
                try:
                    imports.extend(self._parse_import())
                except SyntaxError:
                    self.pos = start
                    body.append(self._recover())
                continue
            cmd = self._parse_cmd()
            if cmd is None:
                cmd = self._recover()
            body.append(cmd)
        return LeanModule(imports=imports, body=body)

    def _parse_def(self) -> LeanDef:
        is_theorem = self._maybe("THEOREM")
        is_lemma = self._maybe("LEMMA")
        is_mutual = self._maybe("MUTUAL")
        is_partial = self._maybe("PARTIAL")
        if not (is_theorem or is_lemma):
            self._expect("DEF")
        name_token = self._expect("ID")
        name = name_token.value
        # Handle qualified names like dist.triangle_inequality
        while self._peek().kind == "DOT" and self._peek(1).kind == "ID":
            self._advance()  # consume DOT
            name += "." + self._expect("ID").value

        params = []
        while self._peek().kind in ("ID", "LPAREN", "LBRACE", "LBRACK"):
            if self._peek().kind == "ID":
                params.append(LeanParam(name=self._advance().value, type=None))
            else:
                params.extend(self._parse_binders())

        return_type = None
        if self._maybe("COLON"):
            return_type = self._parse_expr()

        sig_only = False
        value = None
        if is_theorem or is_lemma:
            # Only the statement is translated: a proof has no runtime meaning
            if self._peek().kind in ("COLONEQ", "EQ", "PIPE"):
                value = LeanBy(tactic=self._parse_tactic())
            else:
                sig_only = True
        elif self._maybe("COLONEQ") or self._maybe("EQ"):
            if self._peek().kind == "BY":
                self._advance()
                value = LeanBy(tactic=self._parse_tactic())
            else:
                value = self._parse_expr()
        elif self._peek().kind == "PIPE":
            return_type, value = self._parse_equations(params, return_type)
        else:
            sig_only = True

        return LeanDef(
            name=name,
            params=params,
            return_type=return_type,
            value=value,
            is_theorem=is_theorem,
            is_lemma=is_lemma,
            is_mutual=is_mutual,
            sig_only=sig_only,
            is_partial=is_partial,
        )

    def _parse_equations(
        self, params: list[LeanParam], fn_type: LeanExpr | None
    ) -> tuple[LeanExpr | None, LeanMatch]:
        """Read ``| p1, p2 => rhs`` equations as a match over fresh parameters.

        Appends one parameter per pattern column to ``params`` and returns the
        result type, with the consumed argument types removed.
        """
        arms, width = self._parse_match_arms()
        taken = {p.name for p in params}
        names: list[str] = []
        for i in range(width):
            name = f"x{i}"
            while name in taken:
                name += "_"
            names.append(name)
            arg_type = None
            if isinstance(fn_type, LeanTypeArrow):
                arg_type, fn_type = fn_type.from_type, fn_type.to_type
            elif fn_type is not None:
                raise SyntaxError("Equation has more patterns than argument types")
            params.append(LeanParam(name=name, type=arg_type))
        return fn_type, LeanMatch(
            expr=self._tuple_of([LeanIdent(name=n) for n in names]), arms=arms
        )

    @staticmethod
    def _tuple_of(elts: list[LeanExpr]) -> LeanExpr:
        return elts[0] if len(elts) == 1 else LeanTupleLit(elts=elts)

    def _parse_binders(self) -> list[LeanParam]:
        params: list[LeanParam] = []
        while self._peek().kind in ("LPAREN", "LBRACE", "LBRACK"):
            open_kind = self._peek().kind
            explicit = open_kind == "LPAREN"
            inst_imp = open_kind == "LBRACK"
            self._advance()

            if inst_imp and self._peek(1).kind != "COLON":
                # Anonymous instance: `[DecidableEq α]`
                typ = self._parse_expr()
                self._expect("RBRACK")
                params.append(
                    LeanParam(name="_", type=typ, explicit=False, is_inst=True)
                )
                continue

            names = []
            while self._peek().kind in ("ID", "WILD"):
                names.append(self._advance().value)
                self._maybe("COMMA")

            if self._peek().kind == "COLON":
                self._advance()
                typ = self._parse_expr()
            else:
                typ = None
            default = self._parse_expr() if self._maybe("COLONEQ") else None

            close_kind = {"LPAREN": "RPAREN", "LBRACE": "RBRACE", "LBRACK": "RBRACK"}[
                open_kind
            ]
            self._expect(close_kind)

            for name in names:
                params.append(
                    LeanParam(
                        name=name,
                        type=typ,
                        default=default,
                        explicit=explicit,
                        is_inst=inst_imp,
                    )
                )
            if not names and typ is None:
                params.append(
                    LeanParam(name="_", type=None, explicit=explicit, is_inst=inst_imp)
                )
        return params

    def _parse_inductive(self) -> LeanInductive:
        self._expect("INDUCTIVE")
        name = self._expect("ID").value
        params = []
        while self._peek().kind in ("LPAREN", "LBRACE", "LBRACK"):
            params.extend(self._parse_binders())
        typ = LeanSort()
        if self._maybe("COLON"):
            typ = self._parse_expr()
        else:
            typ = LeanSort()

        if self._peek().kind == "WHERE":
            self._advance()
        elif self._peek().kind == "COLONEQ":
            self._advance()
        elif self._peek().kind == "EQ":
            self._advance()
        if self._peek().kind == "PIPE":
            self._maybe("PIPE")

        constructors = []
        while self._peek().kind in ("ID", "BOOL"):
            if self._peek().value == "deriving":
                break
            ctor_name = self._advance().value
            ctor_fields = []
            while self._peek().kind in ("LPAREN", "LBRACE", "LBRACK"):
                ctor_fields.extend(self._parse_binders())
            ctor_type = self._parse_expr() if self._maybe("COLON") else None
            constructors.append(LeanConstructor(ctor_name, ctor_fields, ctor_type))
            self._maybe("PIPE")
        return LeanInductive(
            name=name,
            params=params,
            type=typ,
            constructors=constructors,
            deriving=self._parse_deriving(),
        )

    def _parse_deriving(self) -> list[str]:
        if self._peek().value != "deriving":
            return []
        self._advance()
        names = [self._parse_dotted_name()]
        while self._maybe("COMMA"):
            names.append(self._parse_dotted_name())
        return names

    def _parse_structure_header(self, kw: str):
        self._expect(kw)
        name = self._expect("ID").value
        params = []
        while self._peek().kind in ("LPAREN", "LBRACE", "LBRACK"):
            params.extend(self._parse_binders())
        extends = []
        if self._maybe("EXTENDS"):
            extends.append(self._parse_expr())
            while self._maybe("COMMA"):
                extends.append(self._parse_expr())
        if self._maybe("COLON"):
            self._parse_expr()  # result sort, e.g. `: Type`
        self._maybe("WHERE") or self._maybe("COLONEQ")
        # optional constructor name line: `mk ::`
        if self._peek().kind == "ID" and self._peek(1).kind == "DOUBLECOLON":
            self._advance()
            self._advance()
        return name, params, extends, self._parse_struct_fields()

    def _parse_struct_fields(self) -> list[LeanParam]:
        """Parse `structure`/`class` fields, one per line.

        Each field is `names binders* (: type)? (:= default)?`.  The field's
        column bounds its type/default so the next field is not swallowed as
        an application argument.
        """
        fields: list[LeanParam] = []
        outer = self._stop_col
        while self._peek().kind in ("ID", "LPAREN", "LBRACE", "LBRACK") and not (
            self._starts_line() and self._peek().col <= outer
        ):
            if self._peek().value == "deriving":
                break
            col = self._peek().col
            if self._peek().kind != "ID":
                # bracketed field group: `(x y : T)`
                fields.extend(self._parse_binders())
                continue
            names = [self._advance().value]
            while self._peek().kind == "ID" and not self._starts_line():
                names.append(self._advance().value)
            while self._peek().kind in ("LPAREN", "LBRACE", "LBRACK"):
                self._parse_binders()
            typ = None
            default = None
            if self._maybe("COLON"):
                typ = self._with_stop_col(col, self._parse_expr)
            if self._maybe("COLONEQ"):
                default = self._with_stop_col(col, self._parse_expr)
            if typ is None and default is None:
                raise SyntaxError(f"Malformed structure field {names[0]!r}")
            for n in names:
                fields.append(LeanParam(name=n, type=typ, default=default))
        return fields

    def _parse_structure(self) -> LeanStructure:
        name, params, extends, fields = self._parse_structure_header("STRUCTURE")
        deriving = self._parse_deriving()
        return LeanStructure(name, params, extends, fields, deriving)

    def _parse_class(self) -> LeanClass:
        name, params, extends, fields = self._parse_structure_header("CLASS")
        deriving = self._parse_deriving()
        return LeanClass(name, params, extends, fields, deriving)

    def _parse_instance(self) -> LeanInstance:
        self._expect("INSTANCE")
        if self._peek().kind == "LPAREN" and self._peek(1).value == "priority":
            self._parse_binders_or_skip()
        name = self._parse_dotted_name() if self._peek().kind == "ID" else "_"
        params = []
        while self._peek().kind in ("LPAREN", "LBRACE", "LBRACK"):
            params.extend(self._parse_binders())
        self._expect("COLON")
        typ = self._parse_expr()
        methods = []
        value = None
        if self._peek().kind in ("COLONEQ", "EQ"):
            self._advance()
            value = self._parse_expr()
        elif self._maybe("WHERE"):
            outer = self._stop_col
            while self._peek().kind == "ID" and not (
                self._starts_line() and self._peek().col <= outer
            ):
                col = self._peek().col
                mt_name = self._advance().value
                mt_params: list[LeanParam] = []
                while self._peek().kind in ("ID", "WILD", "LPAREN", "LBRACE", "LBRACK"):
                    if self._peek().kind == "ID":
                        mt_params.append(
                            LeanParam(name=self._advance().value, type=None)
                        )
                    elif self._peek().kind == "WILD":
                        self._advance()
                        mt_params.append(LeanParam(name="_", type=None))
                    else:
                        mt_params.extend(self._parse_binders())
                mt_type = None
                if self._maybe("COLON"):
                    mt_type = self._with_stop_col(col, self._parse_expr)
                self._expect("COLONEQ")
                mt_val = self._with_stop_col(col, self._parse_expr)
                methods.append(
                    LeanDef(
                        name=mt_name,
                        params=mt_params,
                        return_type=mt_type,
                        value=mt_val,
                    )
                )
        elif self._peek().kind in ("DEF",):
            while self._peek().kind == "DEF":
                methods.append(self._parse_def())
        return LeanInstance(
            name=name, params=params, type=typ, methods=methods, value=value
        )

    def _parse_binders_or_skip(self):
        depth = 0
        while self._peek().kind != "EOF":
            k = self._advance().kind
            if k == "LPAREN":
                depth += 1
            elif k == "RPAREN":
                depth -= 1
                if depth == 0:
                    return

    def _parse_axiom(self) -> LeanAxiom:
        self._expect("AXIOM")
        name = self._expect("ID").value
        params = []
        while self._peek().kind in ("LPAREN", "LBRACE", "LBRACK"):
            params.extend(self._parse_binders())
        self._expect("COLON")
        typ = self._parse_expr()
        return LeanAxiom(name=name, params=params, type=typ)

    def _parse_example(self) -> LeanExample:
        self._expect("EXAMPLE")
        expr = self._parse_expr()
        return LeanExample(expr=expr)

    def _parse_open(self) -> LeanOpen:
        self._expect("OPEN")
        names = []
        while self._peek().kind == "ID" and not self._starts_line():
            names.append(self._parse_dotted_name())
        return LeanOpen(names=names)

    def _parse_namespace(self) -> LeanNamespace:
        self._expect("NAMESPACE")
        name = self._parse_dotted_name()
        commands = []
        max_iter = 5000
        iter_count = 0
        while self._peek().kind not in ("EOF",) and self._peek().value != "end":
            if iter_count > max_iter:
                raise RuntimeError("_parse_namespace: max iterations exceeded")
            iter_count += 1
            cmd = self._parse_cmd()
            commands.append(cmd if cmd is not None else self._recover())
        if self._peek().value == "end":
            self._advance()
            if self._peek().kind == "ID" and not self._starts_line():
                self._parse_dotted_name()
        return LeanNamespace(name=name, commands=commands)

    def _parse_section(self) -> LeanSection:
        self._expect("SECTION")
        if self._peek().kind == "ID" and not self._starts_line():
            self._parse_dotted_name()
        params = []
        while self._peek().kind in ("LPAREN", "LBRACE", "LBRACK"):
            params.extend(self._parse_binders())
        commands = []
        max_iter = 10000
        iter_count = 0
        while self._peek().kind not in ("EOF",) and self._peek().value != "end":
            if iter_count > max_iter:
                raise RuntimeError("_parse_section: max iterations exceeded")
            iter_count += 1
            cmd = self._parse_cmd()
            commands.append(cmd if cmd is not None else self._recover())
        if self._peek().value == "end":
            self._advance()
            if self._peek().kind == "ID" and not self._starts_line():
                self._parse_dotted_name()
        return LeanSection(params=params, commands=commands)

    def _parse_variable(self) -> LeanVariable:
        self._expect("VARIABLE")
        params = []
        while self._peek().kind in ("LPAREN", "LBRACE", "LBRACK", "ID"):
            if self._peek().kind == "ID":
                name = self._advance().value
                self._expect("COLON")
                typ = self._parse_expr()
                params.append(LeanParam(name=name, type=typ))
            else:
                params.extend(self._parse_binders())
        return LeanVariable(params=params)

    # ---- Expression Parsing (Pratt-style) ----

    _TOK_IS_ATOM = frozenset(
        {
            "ID",
            "NUM",
            "STR",
            "BOOL",
            "FLOAT",
            "CHAR",
            "LPAREN",
            "LBRACK",
            "LBRACE",
            "WILD",
            "FUN",
            "UNION",
            "TURNSTILE",
            "TRIANGLE",
            "LANGLE",
            "RANGLE",
            "EXISTS",
            "PROD",
            "COMPOSE",
            "DIVIDES",
            "EQV",
            "BOT",
            "SUBSET",
            "BIGUNION",
            "UPARROW",
            "SUM",
            "DOWNARROW",
            "AT",
            "BULLET",
            "EMPTYSET",
            "TOP",
            "BIGINF",
            "BY",
            "BACKTICK",
            "HASH",
            "SQUNION",
            "BIGUNION2",
            "INTERSECT",
            "BACKSLASH",
            "IMG",
            "SQCAP",
            "BIGINTER",
            "SUPMINUS",
            "INFINITY",
            "INTEGRAL",
            "PARTIAL",
            "SQRT",
            "LFLOOR",
            "CIRCLE",
            "ANGLE",
            "LCEIL",
            "SUPSET",
            "SQUARE",
            "PRIME",
            "GRADIENT",
            "NAND",
            "YEN",
            "FLAT",
            "RETURN",
            "BALLOT_X",
            "RFLOOR",
            "RCEIL",
            "DOTDOTDOT",
        }
    )

    def _handle_binop(self, lhs: LeanExpr, prec: int, op: str) -> LeanExpr:
        # Left-associative by default: RHS must be at least prec + 1
        # Right-assoc operators (→, ::, ^, <|) pass prec directly so A→B→C = A→(B→C)
        rhs_prec = prec if op in ("→", "::", "^", "<|", "×", "∧", "∨") else prec + 1
        rhs = self._parse_expr(rhs_prec)
        if op == "→":
            return LeanTypeArrow(from_type=lhs, to_type=rhs)
        if op == ":":
            return LeanTypeSpec(expr=lhs, type=rhs)
        return LeanBinOp(left=lhs, op=op, right=rhs)

    def _at_next_command(self) -> bool:
        """True if an atom-like token really opens the next command.

        ``@[attr]``, ``partial``, ``noncomputable``, ``unsafe`` and ``end`` lex as
        atoms, so without this check they are parsed as arguments of the
        expression that ends the previous definition.
        """
        tok = self._peek()
        if tok.kind != "AT" and tok.value not in (
            "partial",
            "noncomputable",
            "unsafe",
            "end",
            "deriving",
        ):
            return False
        return tok.value == "deriving" or self._is_command_start()

    def _parse_expr_until(self, stop_kinds: set[str]) -> LeanExpr:
        if self._peek().kind in stop_kinds:
            raise SyntaxError(
                f"Unexpected stop token {self._peek().kind}({self._peek().value})"
                f" at line {self._peek().line}, col {self._peek().col}"
            )
        lhs = self._parse_prefix()
        if lhs is None:
            t = self._peek()
            raise SyntaxError(
                f"Unexpected token {t.kind}({t.value}) at line {t.line}, col {t.col}"
            )

        while True:
            if self._at_stop() or self._at_next_command():
                break
            tok = self._peek()
            kind = tok.kind
            if kind in stop_kinds:
                break
            if kind in BINARY_OPS and PRECEDENCE.get(kind, 0) >= 0:
                op = BINARY_OPS[kind]
                prec = PRECEDENCE[kind]
                self._advance()
                rhs_prec = prec if op in ("→", "::") else prec + 1
                rhs = self._parse_expr_until(stop_kinds)
                if op == "→":
                    lhs = LeanTypeArrow(from_type=lhs, to_type=rhs)
                elif op == ":":
                    lhs = LeanTypeSpec(expr=lhs, type=rhs)
                else:
                    lhs = LeanBinOp(left=lhs, op=op, right=rhs)
            elif kind == "DOT":
                lhs = self._parse_proj(lhs)
            elif kind == "LBRACK" and self._adjacent_to_prev():
                lhs = self._parse_index(lhs)
            elif kind in self._TOK_IS_ATOM and PRECEDENCE.get("APP", 13) >= 0:
                arg = self._parse_prefix()
                if arg is None:
                    break
                lhs = LeanApp(func=lhs, arg=self._parse_tight_postfix(arg))
            else:
                break

        return lhs

    _APP_PREC = 13

    def _parse_expr(self, min_prec: int = 0) -> LeanExpr:
        lhs = self._parse_prefix()
        if lhs is None:
            t = self._peek()
            raise SyntaxError(
                f"Unexpected token {t.kind}({t.value}) at line {t.line}, col {t.col}"
            )

        while True:
            if self._at_stop() or self._at_next_command():
                break
            tok = self._peek()
            kind = tok.kind
            if kind in BINARY_OPS and PRECEDENCE.get(kind, 0) >= min_prec:
                keeps_symbol = kind == "PIPEOP" or tok.value in ("∧", "∨")
                op = tok.value if keeps_symbol else BINARY_OPS[kind]
                prec = PRECEDENCE[kind]
                self._advance()
                if op == "|>" and self._peek().kind == "DOT":
                    lhs = self._parse_proj(lhs)  # `xs |>.map f` is `(xs).map f`
                    continue
                lhs = self._handle_binop(lhs, prec, op)
            elif kind == "DOT" and self._adjacent_to_prev():
                lhs = self._parse_proj(lhs)
            elif kind == "DOT" and self._APP_PREC >= min_prec:
                lhs = LeanApp(func=lhs, arg=self._pdot())  # `f .ctor`
            elif kind == "LBRACK" and self._adjacent_to_prev():
                lhs = self._parse_index(lhs)
            elif kind in self._TOK_IS_ATOM and PRECEDENCE.get("APP", 13) >= min_prec:
                arg = self._parse_prefix()
                if arg is None:
                    break
                lhs = LeanApp(func=lhs, arg=self._parse_tight_postfix(arg))
            else:
                break

        return lhs

    def _parse_proj(self, lhs: LeanExpr) -> LeanExpr:
        """Parse `.field`, `.1`, and `.2.1` (lexed as DOT FLOAT) projections."""
        self._expect("DOT")
        tok = self._peek()
        if tok.kind == "NUM":
            return LeanProj(expr=lhs, field=self._advance().value)
        if tok.kind == "FLOAT" and tok.value.replace(".", "").isdigit():
            self._advance()
            for part in tok.value.split("."):
                lhs = LeanProj(expr=lhs, field=part)
            return lhs
        return LeanProj(expr=lhs, field=self._field_name())

    def _field_name(self) -> str:
        """A field, with the glued suffix of names like `head?` and `get!`."""
        name = self._expect("ID").value
        if self._peek().value in ("?", "!") and self._adjacent_to_prev():
            name += self._advance().value
        return name

    def _parse_tight_postfix(self, expr: LeanExpr) -> LeanExpr:
        """Apply `.f` / `[i]` written without whitespace to an argument atom.

        In `f x.y a[i]`, the projection and the index bind to `x` and `a`,
        not to the application `f x`.
        """
        while self._adjacent_to_prev() and not self._at_stop():
            kind = self._peek().kind
            if kind == "DOT" and self._peek(1).kind in ("ID", "NUM", "FLOAT"):
                expr = self._parse_proj(expr)
            elif kind == "LBRACK":
                expr = self._parse_index(expr)
            else:
                break
        return expr

    def _parse_index(self, lhs: LeanExpr) -> LeanExpr:
        """Parse `a[i]` element access (the `[` directly follows `a`)."""
        self._expect("LBRACK")
        index = self._with_stop_col(0, self._parse_expr)
        self._expect("RBRACK")
        if self._peek().value in ("?", "!") and self._adjacent_to_prev():
            getter = LeanProj(expr=lhs, field="get" + self._advance().value)
            return LeanApp(func=getter, arg=index)  # `a[i]?` is `a.get? i`
        return LeanIndex(expr=lhs, index=index)

    def _pid(self) -> LeanExpr:
        if self._peek().value in ("Σ", "Σ'"):
            return self._parse_sigma()
        name = self._advance().value
        if name in ("Type", "Sort") and self._peek().value == "*":
            if self._adjacent_to_prev():
                self._advance()  # `Type*`: any universe
        return LeanIdent(name=name)

    def _parse_sigma(self) -> LeanExpr:
        is_psigma = self._advance().value == "Σ'"
        params, _ = self._parse_quant_binders()
        return LeanSigma(params=params, body=self._parse_expr(), is_psigma=is_psigma)

    def _parse_exists(self) -> LeanExpr:
        self._expect("EXISTS")
        params, bounds = self._parse_quant_binders()
        body = self._parse_expr()
        for bound in reversed(bounds):
            body = LeanBinOp(left=bound, op="∧", right=body)
        return LeanExists(params=params, body=body)

    _BINDER_BOUNDS = frozenset({"ELEM", "NOTIN", "LT", "LE", "GT", "GE", "NE"})

    def _parse_quant_binders(self) -> tuple[list[LeanParam], list[LeanExpr]]:
        """Parse binders of ∀/∃/Σ up to and including the separating comma.

        Accepts `x y`, `x y : T`, `(x : T) {y : U}` and `_`. For `x ∈ s` and
        `x < n` the second result holds the condition on `x`.
        """
        params: list[LeanParam] = []
        bounds: list[LeanExpr] = []
        while True:
            kind = self._peek().kind
            if kind in ("LPAREN", "LBRACE", "LBRACK"):
                params.extend(self._parse_binders())
            elif kind in ("ID", "WILD"):
                names = []
                while self._peek().kind in ("ID", "WILD"):
                    names.append(self._advance().value)
                typ = None
                if self._maybe("COLON"):
                    typ = self._parse_expr()
                elif self._peek().kind in self._BINDER_BOUNDS:
                    op = BINARY_OPS[self._advance().kind]
                    limit = self._parse_expr(PRECEDENCE["EQ"] + 1)
                    bounds.extend(LeanBinOp(LeanIdent(n), op, limit) for n in names)
                params.extend(LeanParam(name=n, type=typ) for n in names)
                if typ is not None:
                    break
            else:
                break
        if not self._maybe("COMMA"):
            self._maybe("DOT") or self._maybe("ARROW") or self._maybe("RARROW")
        return params, bounds

    def _pnum(self) -> LeanExpr:
        n_val = int(self._advance().value)
        return LeanNum(value=n_val, is_nat=n_val >= 0)

    def _pfloat(self) -> LeanExpr:
        return LeanFloat(value=float(self._advance().value))

    def _pstr(self) -> LeanExpr:
        return LeanString(value=self._advance().value)

    def _pchar(self) -> LeanExpr:
        return LeanChar(value=self._advance().value)

    def _pbool(self) -> LeanExpr:
        return LeanBool(value=self._advance().value == "true")

    def _pwild(self) -> LeanExpr:
        self._advance()
        return LeanHole()

    def _pcdot(self) -> LeanExpr:
        """`·` stands for an argument of the enclosing parentheses."""
        if self._peek().value != "·" or not self._cdots:
            return self._pwild()
        self._advance()
        name = f"_a{sum(len(names) for names in self._cdots)}"
        self._cdots[-1].append(name)
        return LeanIdent(name=name)

    def _plparen(self) -> LeanExpr:
        self._cdots.append([])
        try:
            expr = self._parse_paren()
        finally:
            names = self._cdots.pop()
        if not names:
            return expr
        params = [LeanParam(name=n, type=None) for n in names]
        return LeanLambda(params=params, body=expr)

    def _parse_paren(self) -> LeanExpr:
        self._advance()
        if self._peek().kind == "RPAREN":
            self._advance()
            return LeanUnit()
        if self._maybe("COLON"):
            typ = self._parse_expr()
            if self._maybe("RPAREN"):
                return LeanTypeSpec(expr=LeanHole(), type=typ)
            self._expect("RPAREN")
        # Named argument: (name := expr)
        if self._peek().kind == "ID" and self._peek(1).kind == "COLONEQ":
            name = self._advance().value
            self._advance()  # consume COLONEQ
            value = self._parse_expr()
            self._expect("RPAREN")
            return LeanNamedArg(name=name, value=value)
        expr = self._parse_expr()
        while self._maybe("COMMA"):
            elts = [expr]
            elts.append(self._parse_expr())
            while self._maybe("COMMA"):
                elts.append(self._parse_expr())
            self._expect("RPAREN")
            return LeanTupleLit(elts=elts)
        if self._maybe("COLON"):
            typ = self._parse_expr()
            expr = LeanTypeSpec(expr=expr, type=typ)
        self._expect("RPAREN")
        return expr

    def _plbrack(self) -> LeanExpr:
        self._advance()
        elts = []
        if self._peek().kind != "RBRACK":
            elts.append(self._parse_expr())
            while self._maybe("COMMA"):
                elts.append(self._parse_expr())
        self._expect("RBRACK")
        return LeanListLit(elts=elts)

    def _plbrace(self) -> LeanExpr:
        self._advance()
        if self._peek().kind == "RBRACE":
            self._advance()
            return LeanUnit()
        if self._peek().kind == "ID" and self._peek(1).kind == "COLONEQ":
            return self._parse_struct_inst()
        if self._peek().kind == "ID" and self._peek(1).kind in ("COLON", "DSLASH"):
            save = self.pos
            try:
                return self._parse_subtype()
            except SyntaxError:
                self.pos = save
        expr = self._with_stop_col(0, self._parse_expr)
        if self._peek().kind == "WITH":
            self._advance()
            inst = self._parse_struct_inst()
            inst.source = expr
            return inst
        if self._maybe("COMMA"):
            return self._parse_tuple_rest(expr)
        self._expect("RBRACE")
        return expr

    def _parse_subtype(self) -> LeanSubtype:
        var = self._expect("ID").value
        typ = None
        if self._maybe("COLON"):
            typ = self._with_stop_col(0, self._parse_expr)
        self._expect("DSLASH")
        pred = self._with_stop_col(0, self._parse_expr)
        self._expect("RBRACE")
        return LeanSubtype(var=var, type=typ, pred=pred)

    def _pminus(self) -> LeanExpr:
        self._advance()
        # Binds tighter than `*` but looser than `^`
        return LeanUnaryOp(op="-", operand=self._parse_expr(PRECEDENCE["HAT"]))

    def _pbang(self) -> LeanExpr:
        # `!b` binds like an argument, but `¬ a = b` negates the comparison
        kind = "BANG" if self._advance().value == "!" else "EQ"
        return LeanUnaryOp(op="¬", operand=self._parse_expr(PRECEDENCE[kind]))

    def _pdot(self) -> LeanExpr:
        self._advance()
        return LeanProj(expr=LeanHole(), field=self._field_name())

    def _phash(self) -> LeanExpr:
        self._advance()
        return self._parse_expr()

    def _plarrow(self) -> LeanExpr:
        """Handle ← (bind) as a prefix expression inside do blocks: (← expr)."""
        self._advance()  # consume ←
        return self._parse_expr()

    def _skip_expr(self) -> LeanExpr:
        """Skip an unrecognized token and return a hole placeholder."""
        self._advance()
        return LeanHole()

    def _parse_expr_by(self) -> LeanExpr:
        """Handle `by` in expression context: (by ...)."""
        self._advance()  # consume by
        return LeanBy(tactic=self._parse_tactic())

    _PREFIX_DISPATCH = {
        "ID": "_pid",
        "NUM": "_pnum",
        "FLOAT": "_pfloat",
        "STR": "_pstr",
        "CHAR": "_pchar",
        "BOOL": "_pbool",
        "WILD": "_pwild",
        "LPAREN": "_plparen",
        "LBRACK": "_plbrack",
        "LBRACE": "_plbrace",
        "FUN": "_parse_lambda",
        "FORALL": "_parse_forall",
        "MATCH": "_parse_match",
        "EXISTS": "_parse_exists",
        "IF": "_parse_if",
        "LET": "_parse_let",
        "HAVE": "_parse_have",
        "SHOW": "_parse_show",
        "CALC": "_parse_calc",
        "DO": "_parse_do",
        "MINUS": "_pminus",
        "BANG": "_pbang",
        "DOT": "_pdot",
        "HASH_EVAL": "_phash",
        "HASH_CHECK": "_phash",
        "LARROW": "_plarrow",
        "BY": "_parse_expr_by",
        "BULLET": "_pcdot",
        "AT": "_skip_expr",
        "HASH": "_phash",
        "BACKTICK": "_skip_expr",
        "UNION": "_skip_expr",
        "TURNSTILE": "_skip_expr",
        "TRIANGLE": "_skip_expr",
        "LANGLE": "_skip_expr",
        "RANGLE": "_skip_expr",
        "PROD": "_skip_expr",
        "COMPOSE": "_skip_expr",
        "DIVIDES": "_skip_expr",
        "EQV": "_skip_expr",
        "BOT": "_skip_expr",
        "SUBSET": "_skip_expr",
        "BIGUNION": "_skip_expr",
        "UPARROW": "_skip_expr",
        "SUM": "_skip_expr",
        "DOWNARROW": "_skip_expr",
        "EMPTYSET": "_skip_expr",
        "TOP": "_skip_expr",
        "BIGINF": "_skip_expr",
        "SQUNION": "_skip_expr",
        "BIGUNION2": "_skip_expr",
        "INTERSECT": "_skip_expr",
        "BACKSLASH": "_skip_expr",
        "SQCAP": "_skip_expr",
        "BIGINTER": "_skip_expr",
        "SUPMINUS": "_skip_expr",
        "INFINITY": "_skip_expr",
        "INTEGRAL": "_skip_expr",
        "PARTIAL": "_skip_expr",
        "SQRT": "_skip_expr",
        "LFLOOR": "_skip_expr",
        "CIRCLE": "_skip_expr",
        "ANGLE": "_skip_expr",
        "LCEIL": "_skip_expr",
        "SUPSET": "_skip_expr",
        "SQUARE": "_skip_expr",
        "PRIME": "_skip_expr",
        "GRADIENT": "_skip_expr",
        "NAND": "_skip_expr",
        "YEN": "_skip_expr",
        "FLAT": "_skip_expr",
        "RETURN": "_skip_expr",
        "BALLOT_X": "_skip_expr",
        "RFLOOR": "_skip_expr",
        "RCEIL": "_skip_expr",
        "DOTDOTDOT": "_skip_expr",
    }

    def _parse_prefix(self) -> LeanExpr | None:
        handler = self._PREFIX_DISPATCH.get(self._peek().kind)
        if handler is not None:
            return getattr(self, handler)()
        return None

    def _parse_struct_inst(self) -> LeanStructInst:
        """Parse `{ f := v, g := w }` (opening brace already consumed).

        An optional trailing `: S` type ascription names the structure.
        """
        name = ""
        fields = []
        while self._peek().kind not in ("RBRACE", "EOF", "COLON"):
            fname = self._expect("ID").value
            self._expect("COLONEQ")
            fval = self._with_stop_col(0, self._parse_expr)
            fields.append((fname, fval))
            self._maybe("COMMA")
        if self._maybe("COLON"):
            ty = self._with_stop_col(0, self._parse_expr)
            if isinstance(ty, LeanIdent):
                name = ty.name
        self._expect("RBRACE")
        return LeanStructInst(struct_name=name, fields=fields)

    def _parse_tuple_rest(self, first: LeanExpr) -> LeanTupleLit:
        elts = [first]
        elts.append(self._parse_expr())
        while self._maybe("COMMA"):
            if self._peek().kind == "RBRACE":
                break
            elts.append(self._parse_expr())
        self._expect("RBRACE")
        return LeanTupleLit(elts=elts)

    def _parse_lambda(self) -> LeanLambda:
        self._advance()
        params = []
        if self._peek().kind == "PIPE":
            _, value = self._parse_equations(params, None)
            return LeanLambda(params=params, body=value)
        while self._peek().kind in ("ID", "LPAREN", "LBRACE", "WILD"):
            if self._peek().kind == "ID":
                params.append(LeanParam(name=self._advance().value, type=None))
            elif self._peek().kind == "WILD":
                self._advance()
                params.append(LeanParam(name="_", type=None))
            else:
                params.extend(self._parse_binders())
        if self._maybe("COLON"):
            typ = self._parse_expr()
            for p in params:
                if p.type is None:
                    p.type = typ
        self._expect("ARROW") if self._peek().kind == "ARROW" else self._expect(
            "RARROW"
        )
        body = self._parse_expr()
        return LeanLambda(params=params, body=body)

    def _parse_forall(self) -> LeanForall:
        self._advance()
        params, bounds = self._parse_quant_binders()
        body = self._parse_expr()
        for bound in reversed(bounds):
            body = LeanTypeArrow(from_type=bound, to_type=body)
        return LeanForall(params=params, body=body)

    def _parse_match(self) -> LeanMatch:
        self._expect("MATCH")
        exprs = [self._parse_scrutinee()]
        while self._maybe("COMMA"):
            exprs.append(self._parse_scrutinee())
        self._expect("WITH")
        arms, _ = self._parse_match_arms(len(exprs))
        return LeanMatch(expr=self._tuple_of(exprs), arms=arms)

    def _parse_scrutinee(self) -> LeanExpr:
        if self._peek().kind in ("ID", "WILD") and self._peek(1).kind == "COLON":
            self._advance()  # `match h : e with` also names the equation
            self._advance()
        return self._parse_expr()

    def _parse_match_arms(self, width: int = 0) -> tuple[list[LeanMatchArm], int]:
        """Read ``| p1, p2 => rhs`` arms; also return the number of columns.

        An arm on a line left of the first one belongs to an enclosing match.
        Several columns become one tuple pattern.
        """
        arms: list[LeanMatchArm] = []
        first_col = self._peek().col
        while (
            self._peek().kind == "PIPE"
            and not (self._starts_line() and self._peek().col < first_col)
        ) or (not arms and self._peek().kind in self._PATTERN_DISPATCH):
            self._maybe("PIPE")
            rows = [self._parse_pattern_row()]
            while self._maybe("PIPE"):
                rows.append(self._parse_pattern_row())
            self._expect("ARROW")
            width = width or len(rows[0])
            if any(len(row) != width for row in rows):
                raise SyntaxError("Match arms have different numbers of patterns")
            rhs = self._parse_expr()
            if width == 1:
                pats = [row[0] for row in rows]
                pat = pats[0] if len(pats) == 1 else LeanPatternOr(patterns=pats)
                arms.append(LeanMatchArm(pattern=pat, rhs=rhs))
            else:
                arms.extend(
                    LeanMatchArm(
                        pattern=LeanPatternCtor(name="Prod.mk", patterns=row), rhs=rhs
                    )
                    for row in rows
                )
        return arms, width

    def _parse_pattern_row(self) -> list[LeanPattern]:
        row = [self._parse_pattern()]
        while self._maybe("COMMA"):
            row.append(self._parse_pattern())
        return row

    def _parse_if(self) -> LeanIf:
        self._expect("IF")
        if self._peek().kind in ("ID", "WILD") and self._peek(1).kind == "COLON":
            self._advance()  # `if h : c` also names the proof
            self._advance()
        cond = self._parse_expr()
        self._expect("THEN")
        then_expr = self._parse_expr()
        else_expr = None
        if self._maybe("ELSE"):
            else_expr = self._parse_expr()
        return LeanIf(cond=cond, then_expr=then_expr, else_expr=else_expr)

    def _parse_let(self) -> LeanLet:
        let_col = self._expect("LET").col
        is_rec = self._maybe("ID", "rec")
        is_mut = self._maybe("MUT") if not is_rec else False
        pattern = None
        if self._peek().kind == "LPAREN":
            # destructuring: `let ⟨a, _, b⟩ := v` / `let (a, b) := v`
            pattern = self._plparen()
            name = "_"
        elif self._peek().kind == "WILD":
            self._advance()
            name = "_"
        else:
            name = self._expect("ID").value
        params = []
        while self._peek().kind in ("LPAREN", "LBRACE", "LBRACK", "ID"):
            if self._peek().kind == "ID":
                params.append(LeanParam(name=self._advance().value, type=None))
            else:
                params.extend(self._parse_binders())
        typ = None
        if self._maybe("COLON"):
            typ = self._parse_expr()
        # The value ends at `in`, `;`, or a line starting at/left of `let`.
        stop_col = max(let_col, self._stop_col)
        if self._peek().kind == "PIPE":
            typ, value = self._with_stop_col(
                stop_col, lambda: self._parse_equations(params, typ)
            )
        elif self._maybe("COLONEQ") or self._maybe("EQ"):
            value = self._with_stop_col(stop_col, self._parse_expr)
        else:
            raise SyntaxError(
                f"Expected := in let at line {self._peek().line}, col {self._peek().col}"
            )
        self._maybe("SEMI") or self._maybe("IN")
        body = self._parse_expr()
        return LeanLet(
            name=name,
            params=params,
            type=typ,
            value=value,
            body=body,
            is_mut=is_mut,
            is_rec=is_rec,
            pattern=pattern,
        )

    def _parse_have(self) -> LeanHave:
        self._expect("HAVE")
        name = None
        if self._peek().kind == "ID" and self.tokens[self.pos + 1].kind == "COLON":
            name = self._advance().value
            self._expect("COLON")
        typ = self._parse_expr()
        self._maybe("COLONEQ") or self._maybe("EQ") or self._maybe("ARROW")
        if self._peek().kind == "BY":
            self._advance()
            value = LeanBy(tactic=self._parse_tactic())
        else:
            value = self._parse_expr()
        if self._peek().kind in ("IN", "SEMI"):
            self._advance() if self._peek().kind == "SEMI" else self._advance()
        body = self._parse_expr()
        return LeanHave(name=name, type=typ, value=value, body=body)

    def _parse_show(self) -> LeanShow:
        self._expect("SHOW")
        typ = self._parse_expr()
        self._expect("BY")
        return LeanShow(type=typ, value=LeanBy(tactic=self._parse_tactic()))

    def _parse_calc(self) -> LeanCalc:
        self._expect("CALC")
        steps = []
        while self._peek().kind != "EOF" and self._peek().kind not in (
            "DEF",
            "THEOREM",
            "INDUCTIVE",
            "STRUCTURE",
        ):
            if self._peek().kind == "ID" or self._peek().kind in ("EQ", "LT", "GT"):
                rel = self._parse_expr()
                self._maybe("COLON") or None
                val = self._parse_expr()
                steps.append(LeanCalcStep(relation=rel, value=val))
            else:
                break
        return LeanCalc(steps=steps)

    def _parse_do(self) -> LeanDo:
        self._expect("DO")
        stmts = []
        last = None
        while self._peek().kind not in (
            "EOF",
            "DEF",
            "THEOREM",
            "INDUCTIVE",
            "STRUCTURE",
            "CLASS",
            "INSTANCE",
            "AXIOM",
        ):
            if self._peek().kind == "LET":
                self._advance()
                is_mut = self._maybe("MUT")
                name = self._expect("ID").value
                self._expect("COLONEQ")
                val = self._parse_expr()
                stmts.append(LeanDoLet(name=name, value=val, is_mut=is_mut))
            elif self._peek().kind == "ID" and self.tokens[self.pos + 1].kind in (
                "ARROW",
                "COLONEQ",
                "LARROW",
            ):
                pat = self._parse_pattern()
                arrow = self._advance()
                val = self._parse_expr()
                stmts.append(LeanDoBind(pattern=pat, value=val))
            elif self._peek().kind == "WILD" and self.tokens[self.pos + 1].kind in (
                "ARROW",
                "COLONEQ",
                "LARROW",
            ):
                pat = self._parse_pattern()
                self._advance()
                val = self._parse_expr()
                stmts.append(LeanDoBind(pattern=pat, value=val))
            else:
                last = self._parse_expr()
                break
        return LeanDo(stmts=stmts, last=last)

    # ---- Patterns ----

    def _parse_pattern(self) -> LeanPattern:
        """``h :: t`` (right-associative, as ``List.cons h t``) or ``n + 1``."""
        head = self._parse_pattern_app()
        if self._maybe("DOUBLECOLON"):
            tail = self._parse_pattern()
            return LeanPatternCtor(name="List.cons", patterns=[head, tail])
        if self._maybe("PLUS"):
            for _ in range(int(self._expect("NUM").value)):
                head = LeanPatternCtor(name="Nat.succ", patterns=[head])
        return head

    def _parse_pattern_app(self) -> LeanPattern:
        """A constructor applied to space-separated arguments: ``List.cons h t``."""
        head = self._parse_pattern_atom()
        if not isinstance(head, LeanPatternIdent):
            return head
        if head.name.startswith("."):
            head = LeanPatternCtor(name=head.name, patterns=[])
        args = []
        while self._peek().kind in self._PATTERN_DISPATCH:
            args.append(self._parse_pattern_atom())
        return LeanPatternCtor(name=head.name, patterns=args) if args else head

    def _ppat_wild(self) -> LeanPattern:
        self._advance()
        return LeanPatternWild()

    def _ppat_num(self) -> LeanPattern:
        return LeanPatternNum(value=int(self._advance().value))

    def _ppat_minus(self) -> LeanPattern:
        self._advance()
        return LeanPatternNum(value=-int(self._expect("NUM").value))

    def _ppat_dot(self) -> LeanPattern:
        self._advance()
        return LeanPatternIdent(name="." + self._expect("ID").value)

    def _ppat_bool(self) -> LeanPattern:
        val = self._advance().value == "true"
        return LeanPatternCtor(name="true" if val else "false", patterns=[])

    def _ppat_id(self) -> LeanPattern:
        name = self._advance().value
        while self._peek().kind == "DOT" and self._peek(1).kind == "ID":
            self._advance()  # consume DOT
            name += "." + self._advance().value
        if name == "List.nil":
            return LeanPatternCtor(name=name, patterns=[])
        return LeanPatternIdent(name=name)

    def _ppat_lbrack(self) -> LeanPattern:
        """``[a, b]``, the same pattern as ``a :: b :: []``."""
        self._advance()
        elts = []
        if self._peek().kind != "RBRACK":
            elts.append(self._parse_pattern())
            while self._maybe("COMMA"):
                elts.append(self._parse_pattern())
        self._expect("RBRACK")
        result: LeanPattern = LeanPatternCtor(name="List.nil", patterns=[])
        for e in reversed(elts):
            result = LeanPatternCtor(name="List.cons", patterns=[e, result])
        return result

    def _ppat_lparen(self) -> LeanPattern:
        self._advance()
        if self._peek().kind == "RPAREN":
            self._advance()
            return LeanPatternWild()  # `()` is the only value of its type
        pat = self._parse_pattern()
        if self._peek().kind == "COMMA":
            elts = [pat]
            while self._maybe("COMMA"):
                elts.append(self._parse_pattern())
            pat = LeanPatternCtor(name="Prod.mk", patterns=elts)
        self._expect("RPAREN")
        return pat

    def _ppat_lit(self) -> LeanPattern:
        return LeanPatternLit(value=self._advance().value)

    _PATTERN_DISPATCH = {
        "WILD": "_ppat_wild",
        "NUM": "_ppat_num",
        "BOOL": "_ppat_bool",
        "ID": "_ppat_id",
        "LPAREN": "_ppat_lparen",
        "LBRACK": "_ppat_lbrack",
        "DOT": "_ppat_dot",
        "MINUS": "_ppat_minus",
        "STR": "_ppat_lit",
        "CHAR": "_ppat_lit",
    }

    def _parse_pattern_atom(self) -> LeanPattern:
        tok = self._peek()
        handler = self._PATTERN_DISPATCH.get(tok.kind)
        if handler is not None:
            return getattr(self, handler)()
        raise SyntaxError(f"Unexpected token in pattern: {tok}")

    # ---- Tactics ----

    _COMMAND_START_KINDS = frozenset(
        {
            "DEF",
            "THEOREM",
            "LEMMA",
            "INDUCTIVE",
            "STRUCTURE",
            "CLASS",
            "INSTANCE",
            "AXIOM",
            "OPEN",
            "NAMESPACE",
            "SECTION",
            "VARIABLE",
        }
    )

    def _is_command_start(self) -> bool:
        """Check if tokens at current position start a new command.

        Skips over @[attr] and public/private/protected modifiers
        without consuming them (restores position after check).
        """
        save = self.pos
        self._skip_attributes_and_visibility()
        tok = self._peek()
        is_cmd = tok.kind in self._COMMAND_START_KINDS or tok.value in (
            "end",
            "partial",  # by value: "∂" shares the PARTIAL kind
        )
        self.pos = save
        return is_cmd

    def _skip_tactic_body(self):
        """Consume all tokens until the next command-starting token.

        Tracks bracket depth so nested brackets inside tactics are handled.
        Stops before @[attr] that precedes a command keyword.
        """
        depth = 0
        max_iter = 10000
        iter_count = 0
        while self._peek().kind not in ("EOF",):
            if iter_count > max_iter:
                raise RuntimeError("_skip_tactic_body: max iterations exceeded")
            iter_count += 1
            if depth == 0 and (self._is_command_start() or self._at_stop()):
                break
            tok = self._peek()
            if tok.kind in ("LBRACK", "LPAREN", "LBRACE"):
                depth += 1
            elif tok.kind in ("RBRACK", "RPAREN", "RBRACE"):
                if depth == 0:
                    break  # closes a bracket opened before `by`: `⟨x, by simp⟩`
                depth -= 1
            self._advance()

    def _parse_tactic(self) -> LeanTactic:
        self._skip_tactic_body()
        return LeanHole()
