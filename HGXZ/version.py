"""版本号。三段式，遵循项目约定（1.2.9 -> 1.3.0，不用 1.2.10）。"""

__version__ = '3.0.5'


def version_string() -> str:
    return f'v{__version__}'
