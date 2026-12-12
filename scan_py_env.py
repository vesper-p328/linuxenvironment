#!/usr/bin/env python3
import argparse
import ast
import os
import sys

SKIP_DIRS = {"/proc", "/sys", "/dev", "/run"}

# ANSI colors
RESET = "\033[0m"
BOLD = "\033[1m"
DIM = "\033[2m"
CYAN = "\033[36m"
GREEN = "\033[32m"
RED = "\033[31m"
YELLOW = "\033[33m"


def print_trans_flag():
    blue = "\033[48;2;91;206;250m"
    pink = "\033[48;2;245;169;184m"
    white = "\033[48;2;255;255;255m"
    stripe = " " * 38
    for color in (blue, pink, white, pink, blue):
        print(f"{color}{stripe}{RESET}")
    print()


class EnvVarVisitor(ast.NodeVisitor):
    def __init__(self):
        self.os_aliases = {"os"}
        self.environ_aliases = {"environ"}
        self.putenv_aliases = set()
        self.unsetenv_aliases = set()
        self.changes = []  # (lineno, op, var_name)

    def _is_environ(self, node):
        if isinstance(node, ast.Name) and node.id in self.environ_aliases:
            return True
        if (
            isinstance(node, ast.Attribute)
            and node.attr == "environ"
            and isinstance(node.value, ast.Name)
            and node.value.id in self.os_aliases
        ):
            return True
        return False

    def _extract_name(self, node):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        try:
            return f"<dynamic: {ast.unparse(node)}>"
        except Exception:
            return "<dynamic>"

    def visit_Import(self, node):
        for alias in node.names:
            if alias.name == "os":
                self.os_aliases.add(alias.asname or "os")
        self.generic_visit(node)

    def visit_ImportFrom(self, node):
        if node.module == "os":
            for alias in node.names:
                name = alias.asname or alias.name
                if alias.name == "environ":
                    self.environ_aliases.add(name)
                elif alias.name == "putenv":
                    self.putenv_aliases.add(name)
                elif alias.name == "unsetenv":
                    self.unsetenv_aliases.add(name)
        self.generic_visit(node)

    def _check_subscript_target(self, target, lineno, op):
        if isinstance(target, ast.Subscript) and self._is_environ(target.value):
            self.changes.append((lineno, op, self._extract_name(target.slice)))

    def visit_Assign(self, node):
        for target in node.targets:
            self._check_subscript_target(target, node.lineno, "SET")
        self.generic_visit(node)

    def visit_AugAssign(self, node):
        self._check_subscript_target(node.target, node.lineno, "SET")
        self.generic_visit(node)

    def visit_AnnAssign(self, node):
        if node.value is not None:
            self._check_subscript_target(node.target, node.lineno, "SET")
        self.generic_visit(node)

    def visit_Delete(self, node):
        for target in node.targets:
            self._check_subscript_target(target, node.lineno, "DEL")
        self.generic_visit(node)

    def visit_Call(self, node):
        func = node.func
        # os.environ.setdefault / pop / update / clear
        if isinstance(func, ast.Attribute) and self._is_environ(func.value):
            method = func.attr
            if method in ("setdefault", "__setitem__") and node.args:
                self.changes.append((node.lineno, "SET", self._extract_name(node.args[0])))
            elif method in ("pop", "__delitem__") and node.args:
                self.changes.append((node.lineno, "DEL", self._extract_name(node.args[0])))
            elif method == "clear":
                self.changes.append((node.lineno, "CLEAR", "*ALL*"))
            elif method == "update":
                if node.args:
                    arg = node.args[0]
                    if isinstance(arg, ast.Dict):
                        for k in arg.keys:
                            var = self._extract_name(k) if k is not None else "<dynamic **dict>"
                            self.changes.append((node.lineno, "SET", var))
                    else:
                        self.changes.append((node.lineno, "SET", self._extract_name(arg)))
                for kw in node.keywords:
                    var = kw.arg if kw.arg else "<dynamic **kwargs>"
                    self.changes.append((node.lineno, "SET", var))

        # os.putenv / os.unsetenv
        elif isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
            if func.value.id in self.os_aliases and func.attr in ("putenv", "unsetenv") and node.args:
                op = "SET" if func.attr == "putenv" else "DEL"
                self.changes.append((node.lineno, op, self._extract_name(node.args[0])))
        elif isinstance(func, ast.Name) and node.args:
            if func.id in self.putenv_aliases:
                self.changes.append((node.lineno, "SET", self._extract_name(node.args[0])))
            elif func.id in self.unsetenv_aliases:
                self.changes.append((node.lineno, "DEL", self._extract_name(node.args[0])))

        self.generic_visit(node)


def is_python_script(path):
    if path.endswith(".py"):
        return True
    if os.access(path, os.X_OK):
        try:
            with open(path, "rb") as f:
                first_line = f.readline(128)
            return first_line.startswith(b"#!") and b"python" in first_line.lower()
        except OSError:
            return False
    return False


def analyze_file(path):
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            tree = ast.parse(f.read(), filename=path)
    except (OSError, SyntaxError, ValueError):
        return None
    visitor = EnvVarVisitor()
    visitor.visit(tree)
    return visitor.changes


def format_op(op):
    colors = {"SET": GREEN, "DEL": RED, "CLEAR": YELLOW}
    return f"{colors.get(op, '')}{op:<5}{RESET}"


def main():
    print_trans_flag()

    parser = argparse.ArgumentParser(
        description="Scan the system for Python scripts and report environment variable changes."
    )
    parser.add_argument(
        "path",
        nargs="?",
        default="/",
        help="Root directory to scan (default: /)",
    )
    parser.add_argument(
        "-a",
        "--all",
        action="store_true",
        help="Show all Python scripts, including ones that do not change environment variables",
    )
    args = parser.parse_args()

    total_scripts = 0
    modified_scripts = 0
    start_path = os.path.abspath(args.path)

    print(f"{BOLD}Scanning:{RESET} {start_path}\n")

    try:
        for root, dirs, files in os.walk(start_path, onerror=lambda _: None):
            dirs[:] = [d for d in dirs if os.path.join(root, d) not in SKIP_DIRS]

            for filename in files:
                full_path = os.path.join(root, filename)
                if os.path.islink(full_path) or not os.path.isfile(full_path):
                    continue
                if not is_python_script(full_path):
                    continue

                total_scripts += 1
                changes = analyze_file(full_path)
                if changes is None:
                    continue

                if changes:
                    modified_scripts += 1
                    print(f"{BOLD}{CYAN}{full_path}{RESET}")
                    for lineno, op, var in changes:
                        print(f"  {DIM}L{lineno:<5}{RESET} {format_op(op)} {var}")
                elif args.all:
                    print(f"{DIM}{full_path} (no env changes){RESET}")
    except KeyboardInterrupt:
        print(f"\n{YELLOW}Scan interrupted.{RESET}")

    print(f"\n{BOLD}Summary:{RESET} {modified_scripts} of {total_scripts} Python scripts modify environment variables.")


if __name__ == "__main__":
    main()
