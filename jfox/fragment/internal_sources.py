"""JFox 内部系统来源标记，用于碎片/prompt 采集过滤。

这些来源产生的内部会话不应进入采集链路，否则会造成自引用死循环
（auto-summary 摘要、已退役的 gem-synth 合成、prompt-judge 判断调用）。
"""

INTERNAL_SOURCES = frozenset({"auto-summary", "gem-synth", "prompt-judge"})
