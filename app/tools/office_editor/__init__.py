from pathlib import Path

from ..base import ToolMetadata, ToolModule
from .router import router

metadata = ToolMetadata(
    id="office-editor",
    name="辦公文件編輯器",
    description="在瀏覽器裡直接開工作區的文書檔、試算表、簡報來檢視與編輯，存檔就回到工作區"
                "（要先設定網頁 Office 伺服器）。",
    icon="office-edit",
    category="檔案編輯",
    requires_setup="office_editor",
    beta=True,
)

tool = ToolModule(
    metadata=metadata,
    router=router,
    templates_dir=Path(__file__).resolve().parent / "templates",
)
