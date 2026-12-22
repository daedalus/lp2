# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- Lean → Python: definitions by equations (`| [] => ... | x :: xs => ...`),
  `variable`s, `match` on several values, `some`/`n + 1` patterns, `·` functions,
  partial application, `|>.`, `<|`, `xs[i]?` and bounded quantifiers
- The Lean library functions that generated Python uses are defined in the output
- Lean → Python → Lean: generated Python records Lean signatures in `# lean:`
  comments, from which `py2lean` restores definitions and theorem statements
- Python → Lean: list and tuple patterns, conditions on a `case`, nested functions

### Changed
- Generated theorems take named hypotheses into account
- Untranslatable expressions raise `NotImplementedError` when they are evaluated

### Fixed
- Python → Lean: loop variables and loop results get their inferred types instead
  of `Nat`, integers are converted in arithmetic with floats, `+` concatenates
  lists of any type, and nested or consecutive loops have distinct names
- Lean → Python: `default` raises `IndexError` instead of `NameError`
- Precedence of `↔`, `<|`, `|>`, `¬`, unary `-`, `^` and the bitwise operators
- Missing parentheses around comparisons in generated Python
- `private` declarations lost lines indented less than the keyword
- Python → Lean dropped nested functions and `case` conditions without a warning,
  wrote `-x` as `neg x`, and read `case True` as a number
- A `match` inside an arm of another `match` took the arms after it
- `∧`, `∨` and `×` were read as `&&`, `||` and `*`

## [0.1.0] - 2026-05-24

### Added
- Initial release
- Python → Lean4 transpiler (functions, types, if/else, recursion, match)
- Lean4 → Python transpiler (def, match, if/then/else, type annotations)
- Custom Lean4 lexer and recursive-descent parser
- CLI interface (lp2 py2lean / lp2 lean2py)
- Python API (py_to_lean, lean_to_py, convert_str, convert_file)
- Full pytest suite with 42 tests
- Round-trip fidelity for supported constructs

[0.1.0]: https://github.com/daedalus/lp2/releases/tag/v0.1.0
