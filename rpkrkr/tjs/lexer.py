# -*- coding: utf-8 -*-
r"""Tokenize TJS2 source according to the rules in tjsLex.cpp and tjs.y.

Python defines the lexical rules. An optional native scanner locates common tokens.
"""

import re

from .source_native import SOURCE_SPAN_BASES, SOURCE_SPAN_REAL, SOURCE_SPAN_STRING

__all__ = ["Token", "TjsLexError", "Lexer", "tokenize", "KEYWORDS", "token_kind_name"]


class TjsLexError(Exception):
    """Error raised while scanning a TJS token."""

    def __init__(self, message, line=0, col=0, filename=""):
        self.message = message
        self.line = line
        self.col = col
        self.filename = filename
        where = "%s:%d:%d" % (filename or "<tjs>", line, col)
        super().__init__("%s: %s" % (where, message))


# ============================================================================
# Keywords from the TJS grammar.
# ============================================================================

KEYWORDS = {
    "new": "T_NEW",
    "delete": "T_DELETE",
    "typeof": "T_TYPEOF",
    "isvalid": "T_ISVALID",
    "invalidate": "T_INVALIDATE",
    "instanceof": "T_INSTANCEOF",
    "this": "T_THIS",
    "super": "T_SUPER",
    "global": "T_GLOBAL",
    "class": "T_CLASS",
    "continue": "T_CONTINUE",
    "function": "T_FUNCTION",
    "debugger": "T_DEBUGGER",
    "default": "T_DEFAULT",
    "case": "T_CASE",
    "extends": "T_EXTENDS",
    "finally": "T_FINALLY",
    "property": "T_PROPERTY",
    "private": "T_PRIVATE",
    "public": "T_PUBLIC",
    "protected": "T_PROTECTED",
    "static": "T_STATIC",
    "return": "T_RETURN",
    "break": "T_BREAK",
    "export": "T_EXPORT",
    "import": "T_IMPORT",
    "switch": "T_SWITCH",
    "in": "T_IN",
    "incontextof": "T_INCONTEXTOF",
    "for": "T_FOR",
    "while": "T_WHILE",
    "do": "T_DO",
    "if": "T_IF",
    "var": "T_VAR",
    "const": "T_CONST",
    "enum": "T_ENUM",
    "goto": "T_GOTO",
    "throw": "T_THROW",
    "try": "T_TRY",
    "setter": "T_SETTER",
    "getter": "T_GETTER",
    "else": "T_ELSE",
    "catch": "T_CATCH",
    "synchronized": "T_SYNCHRONIZED",
    "with": "T_WITH",
    "int": "T_INT",
    "real": "T_REAL",
    "string": "T_STRING",
    "octet": "T_OCTET",
    "false": "T_FALSE",
    "null": "T_NULL",
    "true": "T_TRUE",
    "void": "T_VOID",
    "NaN": "T_NAN",
    "Infinity": "T_INFINITY",
}

#: Multi-character operators checked longest first.
OPERATORS = [
    ">>>=", "||=", "&&=", "<<=", ">>=",
    "===", "!==", "<->", ">>>",
    "...", "||", "&&", "==", "!=", "=>", "<=", ">=", "<<", ">>",
    "++", "--", "+=", "-=", "*=", "/=", "%=", "&=", "|=", "^=", "\\=",
    "+", "-", "*", "/", "%", "=", "<", ">", "!", "~", "?", ":", ";",
    ",", ".", "(", ")", "[", "]", "{", "}", "#", "$", "&", "|", "^", "\\",
]

_OPERATORS_BY_START = {}
for _operator in OPERATORS:
    _OPERATORS_BY_START.setdefault(_operator[0], []).append(_operator)
_OPERATOR_VALUES = {operator: operator for operator in OPERATORS}

#: Map operators to TJS grammar tokens.
OP_TO_TOKEN = {
    ",": "T_COMMA",
    "=": "T_EQUAL",
    "&=": "T_AMPERSANDEQUAL",
    "|=": "T_VERTLINEEQUAL",
    "^=": "T_CHEVRONEQUAL",
    "-=": "T_MINUSEQUAL",
    "+=": "T_PLUSEQUAL",
    "%=": "T_PERCENTEQUAL",
    "/=": "T_SLASHEQUAL",
    "\\=": "T_BACKSLASHEQUAL",
    "*=": "T_ASTERISKEQUAL",
    "||=": "T_LOGICALOREQUAL",
    "&&=": "T_LOGICALANDEQUAL",
    ">>>=": "T_RBITSHIFTEQUAL",
    "<<=": "T_LARITHSHIFTEQUAL",
    ">>=": "T_RARITHSHIFTEQUAL",
    "?": "T_QUESTION",
    "||": "T_LOGICALOR",
    "&&": "T_LOGICALAND",
    "|": "T_VERTLINE",
    "^": "T_CHEVRON",
    "&": "T_AMPERSAND",
    "!=": "T_NOTEQUAL",
    "==": "T_EQUALEQUAL",
    # The lexer maps => to the comma token in dictionary literals.
    "=>": "T_COMMA",
    "!==": "T_DISCNOTEQUAL",
    "===": "T_DISCEQUAL",
    "<->": "T_SWAP",
    "<": "T_LT",
    ">": "T_GT",
    "<=": "T_LTOREQUAL",
    ">=": "T_GTOREQUAL",
    ">>": "T_RARITHSHIFT",
    "<<": "T_LARITHSHIFT",
    ">>>": "T_RBITSHIFT",
    "%": "T_PERCENT",
    "/": "T_SLASH",
    "\\": "T_BACKSLASH",
    "*": "T_ASTERISK",
    "!": "T_EXCRAMATION",
    "~": "T_TILDE",
    "--": "T_DECREMENT",
    "++": "T_INCREMENT",
    "+": "T_PLUS",
    "-": "T_MINUS",
    "#": "T_SHARP",
    "$": "T_DOLLAR",
    "(": "T_LPARENTHESIS",
    ".": "T_DOT",
    "[": "T_LBRACKET",
    "]": "T_RBRACKET",
    ")": "T_RPARENTHESIS",
    ":": "T_COLON",
    ";": "T_SEMICOLON",
    "{": "T_LBRACE",
    "}": "T_RBRACE",
    "...": "T_OMIT",
}

#: Token types that allow a regex literal to follow.
_REGEX_PRECEDING = frozenset((
    "T_EQUAL", "T_AMPERSANDEQUAL", "T_VERTLINEEQUAL", "T_CHEVRONEQUAL",
    "T_MINUSEQUAL", "T_PLUSEQUAL", "T_PERCENTEQUAL", "T_SLASHEQUAL",
    "T_BACKSLASHEQUAL", "T_ASTERISKEQUAL", "T_LOGICALOREQUAL",
    "T_LOGICALANDEQUAL", "T_RBITSHIFTEQUAL", "T_LARITHSHIFTEQUAL",
    "T_RARITHSHIFTEQUAL", "T_QUESTION", "T_LOGICALOR", "T_LOGICALAND",
    "T_VERTLINE", "T_CHEVRON", "T_AMPERSAND", "T_NOTEQUAL", "T_EQUALEQUAL",
    "T_DISCNOTEQUAL", "T_DISCEQUAL", "T_SWAP", "T_LT", "T_GT", "T_LTOREQUAL",
    "T_GTOREQUAL", "T_RARITHSHIFT", "T_LARITHSHIFT", "T_RBITSHIFT",
    "T_PERCENT", "T_SLASH", "T_BACKSLASH", "T_ASTERISK", "T_EXCRAMATION",
    "T_TILDE", "T_DECREMENT", "T_INCREMENT", "T_PLUS", "T_MINUS", "T_SHARP",
    "T_DOLLAR", "T_LPARENTHESIS", "T_LBRACKET", "T_LBRACE", "T_COMMA",
    "T_COLON", "T_SEMICOLON", "T_RETURN", "T_CASE", "T_THROW", "T_IF",
    "T_ELSE", "T_WHILE", "T_DO", "T_FOR", "T_SWITCH", "T_IN",
    "T_INCONTEXTOF", "T_NEW", "T_DELETE", "T_TYPEOF", "T_INSTANCEOF",
    "T_ISVALID", "T_T_VOID",
))

#: Literal values represented by keywords.
LITERAL_TOKENS = {
    "T_TRUE": True,
    "T_FALSE": False,
    "T_NULL": None,
    "T_NAN": float("nan"),
    "T_INFINITY": float("inf"),
}


def _identifier_token(word, previous_kind):
    # A member access dot makes even a keyword a bare name.
    if previous_kind != "T_DOT":
        kind = KEYWORDS.get(word)
        if kind is not None:
            return kind, LITERAL_TOKENS.get(kind, word)
    return "T_SYMBOL", word


def token_kind_name(kind):
    return kind


class Token:
    """A token with its value and source location."""

    __slots__ = ("kind", "value", "line", "col")

    def __init__(self, kind, value, line, col):
        self.kind = kind
        self.value = value
        self.line = line
        self.col = col

    def __repr__(self):
        return "Token(%s, %r, %d:%d)" % (self.kind, self.value, self.line, self.col)


# ============================================================================
# Character classification.
# ============================================================================

_IS_DIGIT = frozenset("0123456789")
_IS_HEX = frozenset("0123456789abcdefABCDEF")
_IS_OCT = frozenset("01234567")
_IS_BIN = frozenset("01")
_SPACE_RUN = re.compile(r"[ \t\r\n\f\v]+")
_LOW_IDENTIFIER_CHARS = "_" + "".join(chr(code) for code in range(256) if chr(code).isalnum())
_IDENTIFIER_RUN = re.compile("[" + re.escape(_LOW_IDENTIFIER_CHARS) + r"\u0100-\U0010ffff]+")

_SIMPLE_ESCAPES = {
    "a": "\x07", "b": "\x08", "f": "\x0c", "n": "\n",
    "r": "\r", "t": "\t", "v": "\x0b",
    "\\": "\\", "'": "'", '"': '"', "?": "?", "0": "\x00",
}


class Lexer:
    """Scan a stream of TJS2 tokens."""

    def __init__(self, source, filename="<tjs>", *, line_offset=0, directive=None):
        self.source = source.replace("\r\n", "\n").replace("\r", "\n")
        self.filename = filename
        self.pos = 0
        self.line = 1 + line_offset
        self.col = 1
        self.length = len(self.source)
        self.directive = directive
        self.tokens = []
        self._prev_kind = None
        self._last_significant = None
        self.discarded_source = None
        self.source_offset = 0


    def _error(self, msg):
        raise TjsLexError(msg, self.line, self.col, self.filename)

    def _peek(self, offset=0):
        i = self.pos + offset
        if i < self.length:
            return self.source[i]
        return ""

    def _advance(self, n=1):
        for _ in range(n):
            if self.pos >= self.length:
                return
            ch = self.source[self.pos]
            self.pos += 1
            if ch == "\n":
                self.line += 1
                self.col = 1
            else:
                self.col += 1

    def _add(self, kind, value=None):
        tok = Token(kind, value, self.line, self.col)
        self.tokens.append(tok)
        self._prev_kind = kind
        if kind not in ("T_SEMICOLON",):
            self._last_significant = kind
        return tok

    # Whitespace and comments.

    def _skip_space_and_comments(self):
        bulk = type(self) is Lexer and type(self.source) is str
        while self.pos < self.length:
            ch = self._peek()

            if ch in " \t\r\n\f\v":
                if not bulk:
                    self._advance()
                    continue
                start = self.pos
                stop = _SPACE_RUN.match(self.source, start).end()
                breaks = self.source.count("\n", start, stop)
                if breaks:
                    self.line += breaks
                    self.col = stop - self.source.rfind("\n", start, stop)
                else:
                    self.col += stop - start
                self.pos = stop
                continue

            if ch == "/" and self._peek(1) == "/":
                if not bulk:
                    while self.pos < self.length and self._peek() != "\n":
                        self._advance()
                    continue
                stop = self.source.find("\n", self.pos + 2)
                if stop < 0:
                    stop = self.length
                self.col += stop - self.pos
                self.pos = stop
                continue

            # TJS block comments support nesting.
            if ch == "/" and self._peek(1) == "*":
                self._advance(2)
                level = 0
                while self.pos < self.length:
                    if self._peek() == "/" and self._peek(1) == "*":
                        level += 1
                        self._advance(2)
                        continue
                    if self._peek() == "*" and self._peek(1) == "/":
                        if level == 0:
                            self._advance(2)
                            break
                        level -= 1
                        self._advance(2)
                        continue
                    self._advance()
                else:
                    self._error("未闭合的块注释")
                continue

            break

    # String literals.

    def _read_string(self, quote):
        """Read and decode a single- or double-quoted string."""
        self._advance()
        out = []
        while self.pos < self.length:
            ch = self._peek()

            if ch == quote:
                self._advance()
                # Concatenate adjacent strings with the same quote type across whitespace.
                while self.pos < self.length and self._peek() in " \t\r\n\f\v":
                    self._advance()
                if self._peek() == quote:
                    self._advance()
                    continue
                return "".join(out)

            # TJSInternalParseString permits newline characters inside a string.

            if ch == "\\":
                out.append(self._read_escape())
                continue

            out.append(ch)
            self._advance()

        self._error("字符串未闭合")

    def _read_escape(self):
        self._advance()
        esc = self._peek()
        if not esc:
            self._error("字符串转义不完整")
        self._advance()
        if esc in _SIMPLE_ESCAPES:
            return _SIMPLE_ESCAPES[esc]
        if esc in ("x", "X", "u"):
            return self._read_hex_escape(4 if esc == "u" else 2)
        if esc in _IS_OCT:
            digits = esc
            while len(digits) < 3 and self._peek() in _IS_OCT:
                digits += self._peek()
                self._advance()
            return chr(int(digits, 8))
        return esc

    def _read_embedded_string(self, quote):
        self._advance()
        parts, chars = [], []
        while self.pos < self.length:
            ch = self._peek()
            if ch == quote:
                self._advance()
                self._skip_space_and_comments()
                if self._peek() == quote:
                    self._advance()
                    continue
                parts.append("".join(chars))
                return parts
            if ch == "\\":
                chars.append(self._read_escape())
                continue
            if ch == "&" or (ch == "$" and self._peek(1) == "{"):
                parts.append("".join(chars))
                chars.clear()
                self._advance(1 if ch == "&" else 2)
                nested = Lexer(self.source[self.pos:], self.filename, line_offset=self.line - 1,
                               directive=self.directive)
                nested.discarded_source = self.discarded_source
                nested.source_offset = self.source_offset + self.pos
                parts.append(nested.tokenize(stop=";" if ch == "&" else "}", require_stop=True))
                self._advance(nested.pos + 1)
                continue
            chars.append(ch)
            self._advance()
        self._error("字符串未闭合")

    def _read_directive_argument(self):
        self._skip_space_and_comments()
        if self._peek() != "(":
            self._error("Expected a preprocessor expression")
        self._advance()
        start = self.pos
        depth = 1
        while self.pos < self.length:
            ch = self._peek()
            self._advance()
            depth += (ch == "(") - (ch == ")")
            if not depth:
                return self.source[start:self.pos - 1]
        self._error("Unterminated preprocessor expression")

    def _read_hex_escape(self, n):
        digits = ""
        for _ in range(n):
            ch = self._peek()
            if ch and ch in _IS_HEX:
                digits += ch
                self._advance()
            else:
                self._error("\\x/\\u 转义缺少十六进制数字")
        return chr(int(digits, 16))

    # Numeric literals.

    def _read_number(self):
        """Parse a TJS numeric literal as an integer or real."""
        start_pos = self.pos
        start_line, start_col = self.line, self.col

        text = []

        if self._peek() == "0" and self._peek(1) in ("x", "X"):
            self._advance(2)
            digits = ""
            while self._peek() and self._peek() in _IS_HEX:
                digits += self._peek()
                self._advance()
            if not digits:
                self._error("十六进制字面量缺少数字")

            # Hexadecimal floating-point form, such as 0x1.8p3.
            if self._peek() == "." or self._peek() in ("p", "P"):
                frac = ""
                if self._peek() == ".":
                    self._advance()
                    while self._peek() and self._peek() in _IS_HEX:
                        frac += self._peek()
                        self._advance()
                exp = 0
                if self._peek() in ("p", "P"):
                    self._advance()
                    sign = 1
                    if self._peek() in ("+", "-"):
                        if self._peek() == "-":
                            sign = -1
                        self._advance()
                    ed = ""
                    while self._peek() and self._peek() in _IS_DIGIT:
                        ed += self._peek()
                        self._advance()
                    exp = sign * int(ed or "0")
                value = float(int(digits + frac, 16))
                value *= (2.0 ** (exp - 4 * len(frac)))
                return value

            return int(digits, 16)

        if self._peek() == "0" and self._peek(1) in ("b", "B"):
            self._advance(2)
            digits = ""
            while self._peek() and self._peek() in _IS_BIN:
                digits += self._peek()
                self._advance()
            if not digits:
                self._error("二进制字面量缺少数字")
            return int(digits, 2)

        # Decimal or octal integer and decimal real.
        while self._peek() and self._peek() in _IS_DIGIT:
            text.append(self._peek())
            self._advance()

        is_real = False

        if self._peek() == ".":
            is_real = True
            text.append(".")
            self._advance()
            while self._peek() and self._peek() in _IS_DIGIT:
                text.append(self._peek())
                self._advance()

        if self._peek() in ("e", "E"):
            # An exponent marker must be followed by a digit or sign.
            save_pos = self.pos
            is_real = True
            text.append(self._peek())
            self._advance()
            if self._peek() in ("+", "-"):
                text.append(self._peek())
                self._advance()
            if self._peek() in _IS_DIGIT:
                while self._peek() and self._peek() in _IS_DIGIT:
                    text.append(self._peek())
                    self._advance()
            else:
                # Restore the position when no exponent follows.
                self.pos = save_pos
                text.pop()
                is_real = False

        raw = "".join(text)

        if is_real:
            return float(raw)

        # Treat a leading zero as octal for integers.
        if len(raw) > 1 and raw[0] == "0" and all(c in _IS_OCT for c in raw[1:]):
            return int(raw, 8)

        return int(raw)

    # Identifiers and keywords.

    def _is_ident_start(self, ch):
        return ch == "_" or ch.isalpha() or ord(ch) > 0x00FF

    def _is_ident_part(self, ch):
        return ch == "_" or ch.isalnum() or ord(ch) > 0x00FF

    def _read_identifier(self):
        start = self.pos
        if type(self) is Lexer and type(self.source) is str:
            # Above U+00FF TJS accepts every code point. The generated
            # Latin-1 set mirrors _is_ident_part, including numeric letters.
            self.pos = _IDENTIFIER_RUN.match(self.source, start).end()
            self.col += self.pos - start
        else:
            while self.pos < self.length and self._is_ident_part(self._peek()):
                self._advance()
        return _identifier_token(self.source[start:self.pos], self._prev_kind)

    # Regular expressions.

    def _read_regex(self):
        """Read a regex literal starting at the opening slash."""
        self._advance()
        pattern = []
        in_class = False
        while self.pos < self.length:
            ch = self._peek()
            if ch == "\\":
                pattern.append(ch)
                self._advance()
                if self.pos < self.length:
                    pattern.append(self._peek())
                    self._advance()
                continue
            if ch == "[":
                in_class = True
            elif ch == "]":
                in_class = False
            elif ch == "/" and not in_class:
                self._advance()
                break
            elif ch == "\n":
                self._error("正则未闭合")
            pattern.append(ch)
            self._advance()
        else:
            self._error("正则未闭合")

        flags = ""
        while self._peek() and self._peek().isalpha():
            flags += self._peek()
            self._advance()

        return "".join(pattern), flags

    # Token scanning.

    def _discard_source(self, start):
        if self.discarded_source is not None:
            self.discarded_source.append((self.source_offset + start, self.source_offset + self.pos))

    def _scan_common_tokens(self, scanner):
        if (Lexer._read_number is not _PYTHON_READ_NUMBER or Lexer._read_string is not _PYTHON_READ_STRING
                or _IS_DIGIT is not _PYTHON_DIGITS or _IS_OCT is not _PYTHON_OCT_DIGITS
                or _IS_HEX is not _PYTHON_HEX_DIGITS or _IS_BIN is not _PYTHON_BIN_DIGITS):
            return False
        source = self.source
        tokens = self.tokens
        append = tokens.append
        previous = self._prev_kind
        significant = self._last_significant
        while True:
            batch = scanner.read(self.pos, self.col)
            if batch is None:
                return False
            end, line_delta, col, spans, more = batch
            line = self.line
            first = len(tokens)
            for tag, start, stop, token_line_delta, token_col in spans:
                if tag == 1:
                    kind, value = _identifier_token(source[start:stop], previous)
                elif tag == 2:
                    try:
                        value = _OPERATOR_VALUES[source[start:stop]]
                    except KeyError:
                        # Restore the last committed batch before retrying in Python.
                        del tokens[first:]
                        return False
                    kind = OP_TO_TOKEN.get(value)
                    if kind is None:
                        self.pos, self.line, self.col = stop, line + token_line_delta, token_col
                        self._prev_kind, self._last_significant = previous, significant
                        self._error("未定义的运算符 %r" % value)
                elif tag == SOURCE_SPAN_STRING:
                    quote = source[start:start + 1]
                    close = source.find(quote, start + 1, stop)
                    if quote not in ("'", '"') or close < 0:
                        del tokens[first:]
                        return False
                    kind, value = "T_CONSTVAL", source[start + 1:close]
                    # Strings use the opening quote's column in the original lexer.
                    token_col -= stop - start
                elif tag == SOURCE_SPAN_REAL or tag in SOURCE_SPAN_BASES:
                    kind = "T_CONSTVAL"
                    literal = source[start:stop]
                    try:
                        value = float(literal) if tag == SOURCE_SPAN_REAL else int(literal, SOURCE_SPAN_BASES[tag])
                    except ValueError:
                        del tokens[first:]
                        return False
                else:
                    del tokens[first:]
                    return False
                append(Token(kind, value, line + token_line_delta, token_col))
                previous = kind
                if kind != "T_SEMICOLON":
                    significant = kind
            self.pos, self.line, self.col = end, line + line_delta, col
            self._prev_kind, self._last_significant = previous, significant
            if not more:
                return True

    def tokenize(self, *, stop=None, require_stop=False):
        # Embedded expressions use tokenize(stop=...) and keep their Python delimiter logic.
        if (stop is None and type(self) is Lexer and type(self.source) is str
                and self.pos == 0 and len(self.source) >= 256):
            from .source_native import make_source_scanner

            scanner = make_source_scanner(self.source)
            if scanner is not None:
                try:
                    return self._tokenize(stop, require_stop, scanner)
                finally:
                    scanner.close()
        return self._tokenize(stop, require_stop)

    def _tokenize(self, stop, require_stop, scanner=None):
        depth = 0
        conditional = []
        stopped = False
        source = self.source
        length = self.length
        while True:
            if scanner is not None and all(conditional):
                # A directive callback can replace the source or update the cursor.
                if (self.source is not source or self.length != length or length != len(source)
                        or type(self.tokens) is not list or type(self.line) is not int
                        or type(self.pos) is not int or not 0 <= self.pos <= length
                        or type(self.col) is not int or not 1 <= self.col <= 0xffffffff - length
                        or not self._scan_common_tokens(scanner)):
                    scanner = None
            self._skip_space_and_comments()
            if self.pos >= self.length:
                break

            ch = self._peek()
            line, col = self.line, self.col
            if ch == stop and depth == 0 and all(conditional):
                stopped = True
                break

            if ch == "@":
                start = self.pos
                self._advance()
                directive = next((name for name in ("endif", "set", "if")
                                  if self.source.startswith(name, self.pos)), None)
                if directive:
                    self._advance(len(directive))
                    if directive == "endif":
                        if not conditional:
                            self._error("Unexpected @endif")
                        conditional.pop()
                    else:
                        argument = self._read_directive_argument()
                        result = all(conditional) and self.directive is not None and self.directive(argument)
                        if directive == "if":
                            conditional.append(bool(result))
                    self._discard_source(start)
                    continue
                if not all(conditional):
                    self._discard_source(start)
                    continue
                self._skip_space_and_comments()
                if self._peek() not in ("'", '"'):
                    self._error("Expected an interpolated string or preprocessor directive")
                value = self._read_embedded_string(self._peek())
                token = self._add("T_INTERPOLATION", value)
                token.line, token.col = line, col
                continue

            if not all(conditional):
                start = self.pos
                self._advance()
                self._discard_source(start)
                continue

            depth += (ch in "([{") - (ch in ")]}")

            if ch in ("'", '"'):
                value = self._read_string(ch)
                self._add("T_CONSTVAL", value)
                self.tokens[-1].line = line
                self.tokens[-1].col = col
                continue

            # Octet literal.
            if ch == "<" and self._peek(1) == "%":
                value = self._read_octet()
                self._add("T_CONSTVAL", value)
                continue

            if ch in _IS_DIGIT:
                value = self._read_number()
                self._add("T_CONSTVAL", value)
                continue

            if self._is_ident_start(ch):
                kind, value = self._read_identifier()
                self._add(kind, value)
                continue

            # Use the preceding token to distinguish a regex from division.
            if ch == "/" and self._prev_kind in _REGEX_PRECEDING or \
                    (ch == "/" and self._prev_kind is None):
                pattern, flags = self._read_regex()
                self._add("T_REGEXP", (pattern, flags))
                continue

            # Match the longest operator first.
            matched = None
            for op in _OPERATORS_BY_START.get(ch, ()):
                if self.source.startswith(op, self.pos):
                    matched = op
                    break

            if matched is None:
                self._error("无法识别的字符 %r" % ch)

            self._advance(len(matched))
            kind = OP_TO_TOKEN.get(matched)
            if kind is None:
                self._error("未定义的运算符 %r" % matched)
            self._add(kind, matched)

        if conditional:
            self._error("Missing @endif")
        if require_stop and not stopped:
            self._error("Unterminated embedded expression")
        self._add("T_EOF", None)
        return self.tokens

    def _read_octet(self):
        """Read an octet literal enclosed by <% and %>."""
        self._advance(2)  # <%
        buf = bytearray()
        cur = 0
        leading = True
        while self.pos < self.length:
            ch = self._peek()
            if ch == "%" and self._peek(1) == ">":
                self._advance(2)
                if not leading:
                    buf.append(cur)
                return bytes(buf)
            if ch in _IS_HEX:
                n = int(ch, 16)
                if leading:
                    cur = n
                    leading = False
                else:
                    cur = (cur << 4) + n
                    buf.append(cur & 0xFF)
                    leading = True
                self._advance()
                continue
            if ch in " \t\r\n,":
                if not leading:
                    buf.append(cur)
                    leading = True
                self._advance()
                continue
            self._error("Octet 字面量中出现非法字符 %r" % ch)
        self._error("未闭合的 Octet 字面量")


_PYTHON_READ_NUMBER = Lexer._read_number
_PYTHON_READ_STRING = Lexer._read_string
_PYTHON_DIGITS, _PYTHON_OCT_DIGITS = _IS_DIGIT, _IS_OCT
_PYTHON_HEX_DIGITS, _PYTHON_BIN_DIGITS = _IS_HEX, _IS_BIN


def tokenize(source, filename="<tjs>"):
    """Return the tokens in the source text as a list."""
    return Lexer(source, filename).tokenize()
