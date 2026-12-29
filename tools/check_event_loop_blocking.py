"""找出「在 async 函式裡直接做重活」的地方（會讓整台服務的其他請求一起停住）。

    .venv/bin/python tools/check_event_loop_blocking.py          # 列出，有就回 1

服務只有一個事件迴圈：`async def` 裡同步轉檔、畫頁面、存 PDF、跑子行程的那幾秒，
別人的頁面全部沒有回應。要改成 `await asyncio.to_thread(函式, …)`（或把端點改成 `def`）。

判斷方式：從 `async def` 往下找**不在巢狀函式裡**的呼叫，照 import 對到本站的同步函式，
再往下追；追得到重活（`HEAVY_*`）就列出來。丟給 `to_thread` 的是函式本身、不是呼叫，所以不會誤報。
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

#: 方法名稱就看得出是重活的（PyMuPDF 畫頁 / 併頁 / 找表格、OpenCV、OCR）
HEAVY_ATTRS = {
    "get_pixmap", "insert_pdf", "find_tables", "show_pdf_page", "subset_fonts", "ez_save",
    "apply_redactions", "getToUnicode", "readtext", "image_to_data", "image_to_string",
    "extract_image", "get_text", "get_textpage", "get_drawings", "search_for", "get_texttrace",
    "communicate", "check_output", "check_call", "insert_image", "insert_htmlbox",
}
#: 完整寫法才算的
HEAVY_CALLS = {
    "subprocess.run", "subprocess.check_output", "subprocess.check_call", "time.sleep",
    "urllib.request.urlopen", "requests.get", "requests.post", "httpx.get", "httpx.post", "httpx.request",
    "httpx.stream", "openpyxl.load_workbook", "docx.Document", "pdfplumber.open", "pikepdf.open",
    "smtplib.SMTP", "smtplib.SMTP_SSL",
}
#: 本站自己的類別裡，名字太普通、不能只憑方法名稱就認定的（`d.get(…)` 會全部中）
PLAIN_NAMES = {"get", "set", "save", "load", "run", "add", "update", "delete", "list", "close", "submit",
               "start", "stop", "write", "read", "open", "search", "create", "apply", "render", "remove"}
#: 開出來的文件 / 圖片物件，在它身上呼叫這些才算（`settings.save()` 這種只寫小 JSON 的不算）
OPENERS = {"fitz.open", "pymupdf.open", "PIL.Image.open", "PIL.Image.new", "fitz.Document", "pikepdf.open", "httpx.Client"}
HEAVY_ON_OPENED = {"get", "post", "put", "request", "stream", "send", "save", "tobytes", "write", "convert", "resize", "thumbnail", "rotate", "transpose"}
#: 整個服務只算一次、之後拿快取的（靜態看不出快取）；啟動時在背景先算好（`app/main.py` 的 `_warm_caches`）
ONCE = {
    "app.core.host_stats._is_container": "是不是在容器裡，結果不會變",
    "app.core.notify_email_assets.site_logo_png": "信件用的標誌縮圖，換標誌才重算",
    "app.core.notify_email_assets.named_icon_png": "信件用的功能圖示",
}
_FUNCS = (ast.FunctionDef, ast.AsyncFunctionDef)


class Module:
    def __init__(self, path: Path, name: str):
        self.path, self.name = path, name
        self.tree = ast.parse(path.read_text(encoding="utf-8"))
        self.funcs: dict[str, ast.AST] = {}
        self.aliases: dict[str, str] = {}
        for node in self.tree.body:
            if isinstance(node, _FUNCS):
                self.funcs[node.name] = node
            elif isinstance(node, ast.ClassDef):
                for sub in node.body:
                    if isinstance(sub, _FUNCS):
                        self.funcs[f"{node.name}.{sub.name}"] = sub
        self.aliases = self.imports(self.tree.body)
        self.aliases.update(self.assigned())

    def assigned(self) -> dict[str, str]:
        """模組層級的 `STORE = Store(…)`（當成那個類別）與 `a, b = STORE.a, STORE.b`（照著追到方法）。

        不認得的話，`模組.a()` 會退回「照方法名稱猜」：猜到別的類別是誤報，真的重活反而追不到。
        """
        classes = {n.name for n in self.tree.body if isinstance(n, ast.ClassDef)}
        known = dict(self.aliases)
        out: dict[str, str] = {}

        def full(node) -> str:
            if not isinstance(node, (ast.Name, ast.Attribute)):
                return ""
            head, _, rest = ast.unparse(node).partition(".")
            base = f"{self.name}.{head}" if head in classes else known.get(head, "")
            return f"{base}.{rest}" if base and rest else base

        for node in self.tree.body:
            if not isinstance(node, ast.Assign) or len(node.targets) != 1:
                continue
            left, right = node.targets[0], node.value
            pairs = zip(left.elts, right.elts) if isinstance(left, ast.Tuple) and isinstance(right, ast.Tuple) else [(left, right)]
            for name, value in pairs:
                if not isinstance(name, ast.Name) or name.id in self.funcs:
                    continue
                if isinstance(value, ast.Call):
                    target = full(value.func)
                    if not target.rpartition(".")[2][:1].isupper():      # 只認類別；一般函式的回傳值看不出型別
                        continue
                else:
                    target = full(value)
                if target:
                    out[name.id] = known[name.id] = target
        return out

    def imports(self, body) -> dict[str, str]:
        out: dict[str, str] = {}
        is_pkg = self.path.name == "__init__.py"
        for top in body:
            for node in ast.walk(top):
                if isinstance(node, ast.Import):
                    for a in node.names:
                        out[a.asname or a.name.split(".")[0]] = a.name if a.asname else a.name.split(".")[0]
                elif isinstance(node, ast.ImportFrom):
                    base = node.module or ""
                    if node.level:
                        parts = self.name.split(".")
                        cut = node.level - (1 if is_pkg else 0)
                        parts = parts[: len(parts) - cut] if cut else parts
                        base = ".".join(parts + ([base] if base else []))
                    for a in node.names:
                        out[a.asname or a.name] = f"{base}.{a.name}"
        return out


def load(root: Path) -> dict[str, Module]:
    mods = {}
    for p in sorted((root / "app").rglob("*.py")):
        rel = p.relative_to(root).with_suffix("")
        parts = list(rel.parts)
        if parts[-1] == "__init__":
            parts.pop()
        mods[".".join(parts)] = Module(p, ".".join(parts))
    return mods


def own_calls(fn: ast.AST):
    """函式本體裡的呼叫；巢狀函式與 lambda 只是定義，不算。"""
    stack = list(fn.body)
    while stack:
        node = stack.pop()
        if isinstance(node, (*_FUNCS, ast.Lambda, ast.ClassDef)):
            continue
        if isinstance(node, ast.Call):
            yield node
        stack.extend(ast.iter_child_nodes(node))


def is_generator(fn: ast.AST) -> bool:
    stack = list(fn.body)
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.Yield, ast.YieldFrom)):
            return True
        if not isinstance(node, (*_FUNCS, ast.Lambda, ast.ClassDef)):
            stack.extend(ast.iter_child_nodes(node))
    return False


def nested(fn: ast.AST) -> dict[str, ast.AST]:
    out = {}
    stack = list(fn.body)
    while stack:
        node = stack.pop()
        if isinstance(node, _FUNCS):
            out[node.name] = node
            continue
        stack.extend(ast.iter_child_nodes(node))
    return out


def opened_names(fn: ast.AST, names: dict[str, str]) -> set[str]:
    """這個函式裡哪些變數是開出來的文件 / 圖片（含從它再衍生的 `img = img.convert(…)`）。"""
    out: set[str] = set()

    def is_open(v) -> bool:
        while isinstance(v, ast.Call):
            d = ast.unparse(v.func)
            head, _, rest = d.partition(".")
            if f"{names.get(head, head)}.{rest}".strip(".") in OPENERS:
                return True
            v = v.func.value if isinstance(v.func, ast.Attribute) else None
        return isinstance(v, ast.Name) and v.id in out

    for _ in range(2):
        for node in ast.walk(fn):
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call) and is_open(node.value):
                out |= {t.id for t in node.targets if isinstance(t, ast.Name)}
            elif isinstance(node, (ast.With, ast.AsyncWith)):
                for it in node.items:
                    if isinstance(it.optional_vars, ast.Name) and is_open(it.context_expr):
                        out.add(it.optional_vars.id)
    return out


class Audit:
    def __init__(self, root: Path = ROOT):
        self.mods = load(root)
        self.memo: dict[int, tuple] = {}
        #: 本站類別裡會做重活的方法名稱 → 呼叫鏈（`client.chat(…)` 的 client 是哪個類別，靜態看不出來）
        self.methods: dict[str, tuple] = {}
        found: dict[str, tuple] = {}
        for mod in self.mods.values():
            for name, fn in mod.funcs.items():
                cls, _, meth = name.rpartition(".")
                if cls and isinstance(fn, ast.FunctionDef) and meth not in PLAIN_NAMES and not meth.startswith("__"):
                    chain = self.heavy(mod, fn, cls)
                    if chain:
                        found.setdefault(meth, (name, *chain))
        self.methods = found
        self.memo.clear()

    def resolve(self, mod: Module, local: dict, scope: dict, cls: str, func: ast.AST):
        """呼叫 → (模組, 函式, 類別)；對不到回 None。"""
        try:
            dotted = ast.unparse(func)
        except Exception:
            return None, ""
        head, _, rest = dotted.partition(".")
        if not rest and head in scope:
            return (mod, scope[head], cls), dotted
        if head == "self" and cls and f"{cls}.{rest}" in mod.funcs:
            return (mod, mod.funcs[f"{cls}.{rest}"], cls), dotted
        if not rest and head in mod.funcs and head not in local:
            return (mod, mod.funcs[head], ""), dotted
        target = local.get(head) or mod.aliases.get(head)
        full = f"{target}.{rest}" if target and rest else (target or dotted)
        for _ in range(4):                       # 套件的 __init__ 可能再轉出一次
            m, _, name = full.rpartition(".")
            if m in self.mods:
                if name in self.mods[m].funcs:
                    return (self.mods[m], self.mods[m].funcs[name], ""), full
                again = self.mods[m].aliases.get(name)
                if again and again != full:
                    full = again
                    continue
            m2, _, c = m.rpartition(".")
            if m2 in self.mods and f"{c}.{name}" in self.mods[m2].funcs:
                return (self.mods[m2], self.mods[m2].funcs[f"{c}.{name}"], c), full
            again = self.mods[m2].aliases.get(c) if m2 in self.mods else None
            if again and again != m:             # 類別是別的檔案定義、或 c 是那個類別的實例
                full = f"{again}.{name}"
                continue
            break
        return None, full

    def heavy(self, mod: Module, fn: ast.AST, cls: str = "", scope: dict | None = None) -> tuple:
        """這個函式（同步執行時）會做到的第一件重活：呼叫鏈；沒有就是空的。"""
        key = id(fn)
        if key in self.memo:
            return self.memo[key]
        self.memo[key] = ()                      # 遞迴先當沒有
        found = self.first_heavy(mod, fn, cls, scope or {})
        self.memo[key] = found[0][1] if found else ()
        return self.memo[key]

    def first_heavy(self, mod, fn, cls, scope, every: bool = False) -> list:
        local = mod.imports(fn.body)
        scope = {**scope, **nested(fn)}
        opened = opened_names(fn, {**mod.aliases, **local})
        out = []
        for call in sorted(own_calls(fn), key=lambda c: (c.lineno, c.col_offset)):
            hit, full = self.resolve(mod, local, scope, cls, call.func)
            chain = ()
            if hit:
                m, f, c = hit
                if isinstance(f, ast.AsyncFunctionDef):
                    continue                     # 自己會被當成一個 async 函式檢查
                if f"{m.name}.{f.name}" in ONCE:
                    continue
                if is_generator(f):
                    continue                     # 呼叫產生器還不會執行；丟給 StreamingResponse 時在執行緒裡跑
                sub = self.heavy(m, f, c, scope if m is mod else {})
                if sub:
                    chain = (f.name, *sub)
            else:
                f = call.func
                attr = f.attr if isinstance(f, ast.Attribute) else ""
                root = f.value if attr else None
                while isinstance(root, ast.Call) and isinstance(root.func, ast.Attribute):
                    root = root.func.value
                on_opened = attr in HEAVY_ON_OPENED and isinstance(root, ast.Name) and root.id in opened
                if full in HEAVY_CALLS or attr in HEAVY_ATTRS or on_opened:
                    chain = (full,)
                elif attr in self.methods:
                    chain = self.methods[attr]
            if chain:
                out.append((call.lineno, chain))
                if not every:
                    break
        return out

    def run(self) -> list[tuple[str, str, int, tuple]]:
        rows = []
        for mod in self.mods.values():
            rel = mod.path.relative_to(ROOT).as_posix() if mod.path.is_relative_to(ROOT) else str(mod.path)
            for node in ast.walk(mod.tree):
                if isinstance(node, ast.AsyncFunctionDef):
                    for line, chain in self.first_heavy(mod, node, "", {}, every=True):
                        rows.append((rel, node.name, line, chain))
        return rows


#: (檔案, 函式)：為什麼可以留著
ALLOWED: dict[tuple[str, str], str] = {}


def main() -> int:
    rows = [r for r in Audit().run() if (r[0], r[1]) not in ALLOWED]
    for rel, name, line, chain in rows:
        print(f"{rel}:{line}  {name}  ->  {' > '.join(chain)}")
    print(f"{len(rows)} 處、{len({(r[0], r[1]) for r in rows})} 個 async 函式")
    return 1 if rows else 0


if __name__ == "__main__":
    sys.exit(main())
