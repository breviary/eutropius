"""Keep one statement that the grammar cannot read from hiding the class or namespace around it."""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass

from tree_sitter import Node, Parser

_TOKEN = re.compile(
    rb"""//[^\n]*|/\*.*?\*/|"(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)+'"""
    rb"""|^[ \t]*\#(?:[^\n\\]|\\.)*|\b(?:public|private|protected)\s*:(?!:)|[;{}()]""",
    re.DOTALL | re.MULTILINE,
)
_CLASS = re.compile(rb"\b(?:class|struct|union)\b[^;(){}=]*(?:\([^()]*\))?[^;(){}=]*$")
_SPACE = re.compile(rb"\b(?:namespace\b[^;(){}=]*|extern\s*\"C\"\s*)$")


@dataclass(frozen=True, slots=True)
class Piece:
    """One statement or declaration, and the block it ends with."""

    start: int
    end: int
    block: tuple[int, int] | None


def repair(source: bytes, parser: Parser) -> bytes:
    """Blank the statements that break what is around them. Positions stay true."""
    if not _is_broken(parser.parse(source).root_node):
        return source
    text = bytearray(source)
    _mend(text, 0, len(text), FILE, parser)
    return bytes(text)


def _is_broken(node: Node) -> bool:
    """Whether an error swallowed a brace, and with it the structure of the file."""
    if not node.has_error:
        return False
    pending = [node]
    while pending:
        current = pending.pop()
        if current.is_missing and current.type in {"{", "}"}:
            return True
        if current.type == "ERROR":
            if any(child.type in {"{", "}"} for child in current.children):
                return True
        elif current.has_error:
            pending += current.children
    return False


BODY = (b"void f(){", b"}")
CLASS = (b"struct S{", b"};")
FILE = (b"", b"")


def _mend(
    text: bytearray, start: int, end: int, around: tuple[bytes, bytes], parser: Parser,
    *, is_strict: bool = False,
) -> None:
    """Strict: also statements whose own error stays inside, but upsets what follows."""
    for piece in list(_pieces(text, start, end)):
        if not _fails(text, piece.start, piece.end, around, parser, is_strict=is_strict):
            continue
        if piece.block:
            first, last = piece.block
            head = bytes(text[piece.start : first - 1])
            inside = FILE if _SPACE.search(head) else CLASS if _CLASS.search(head) else BODY
            for strict in (False, True):
                _mend(text, first, last, inside, parser, is_strict=strict)
                if not _fails(text, piece.start, piece.end, around, parser):
                    break
            else:
                if inside is not BODY or around is FILE and start == 0:
                    continue  # worth more than a clean parse
                _blank(text, piece.start, piece.end)
            continue
        _blank(text, piece.start, piece.end)


def _fails(
    text: bytearray, start: int, end: int, around: tuple[bytes, bytes], parser: Parser,
    *, is_strict: bool = False,
) -> bool:
    before, after = around
    root = parser.parse(before + bytes(text[start:end]) + after).root_node
    return root.has_error if is_strict else _is_broken(root)


def _blank(text: bytearray, start: int, end: int) -> None:
    text[start:end] = re.sub(rb"[^\r\n]", b" ", bytes(text[start:end]))


def _pieces(text: bytearray, start: int, end: int) -> Iterator[Piece]:
    begin, braces, rounds = start, 0, 0
    block: tuple[int, int] | None = None
    opened = start
    for token in _TOKEN.finditer(bytes(text[:end]), start):
        match token[0]:
            case b"{":
                if not braces:
                    opened = token.end()
                braces += 1
            case b"}":
                braces -= 1
                if braces < 0:
                    return
                if not braces and not rounds:
                    block = (opened, token.start())
                    if not re.match(rb"\s*(?:[;,)=.\w*&]|else\b|catch\b|while\b)", text[token.end() : token.end() + 40]) or _is_done(
                        text, begin, opened, token.end()
                    ):
                        yield Piece(begin, token.end(), block)
                        begin, block = token.end(), None
            case b"(" if not braces:
                rounds += 1
            case b")" if not braces:
                rounds = max(rounds - 1, 0)
            case b";" if not braces and not rounds:
                yield Piece(begin, token.end(), block)
                begin, block = token.end(), None
            case word if not braces and not rounds and (word.lstrip()[:1] == b"#" or word[-1:] == b":"):
                begin = token.end() if not text[begin : token.start()].strip() else begin
    if text[begin:end].strip():
        yield Piece(begin, end, block)


def _is_done(text: bytearray, begin: int, opened: int, end: int) -> bool:
    """A function or namespace ends with its brace. A class or a value goes on to `;`."""
    head = bytes(text[begin : opened - 1])
    follows = bytes(text[end : end + 40]).lstrip()
    if follows.startswith((b"else", b"catch", b"while", b";", b",", b")", b".")):
        return False
    return not _CLASS.search(head) and b"=" not in head and b"enum" not in head
