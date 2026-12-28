"""流式工具调用前后，过滤同一轮中已成功发送的整段正文回放。"""


class ToolReplayGuard:
    def __init__(self):
        self.previous = ""
        self.pending = ""
        self.current = []
        self.skipped = 0

    def feed(self, text: str) -> str:
        if not text:
            return ""
        if self.previous:
            text = self.pending + text
            if self.previous.startswith(text):
                self.pending = text
                return ""
            # 短垫话也可能恰好是新句开头，只在全文一致时去掉。
            if len(self.previous) >= 16 and text.startswith(self.previous):
                self.skipped += len(self.previous)
                text = text[len(self.previous):]
            self.previous = self.pending = ""
        self.current.append(text)
        return text

    def finish(self) -> str:
        """流结束或下一次工具调用。只有部分前缀相同就原样放行。"""
        text, self.pending = self.pending, ""
        if text and text == self.previous:
            self.skipped += len(text)
            return ""
        if text:
            self.current.append(text)
        return text

    def boundary(self, sent: bool) -> None:
        # 一次模型输出可能调用多个工具，也可能同时收到 break 和工具钩子。
        if self.current:
            self.previous = "".join(self.current) if sent else ""
            self.current.clear()
