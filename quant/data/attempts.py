"""新闻和社交采集统一按请求次数统计，跳过的请求不计入失败率。"""


class AttemptSummary:
    attempts: int
    ok: int
    empty: int
    failed: int
    skipped: int

    @property
    def failure_ratio(self) -> float:
        evaluated = self.ok + self.empty + self.failed
        if evaluated <= 0:
            return 0.0
        return (self.empty + self.failed) / evaluated

    def count_attempt(self, status: str) -> None:
        self.attempts += 1
        if status == "ok":
            self.ok += 1
        elif status == "empty":
            self.empty += 1
        elif status == "failed":
            self.failed += 1
        else:
            self.skipped += 1
