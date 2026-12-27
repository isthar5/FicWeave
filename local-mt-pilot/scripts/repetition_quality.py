"""Signals for generated repetition; never delete literary text."""
from collections import Counter
import difflib
import re


def sentences(text):
    text = re.sub(r'⟦\d+⟧', '', text)
    values = re.split(r'[。！？!?]+|(?<=[.!?])\s+', text)
    return [re.sub(r'[^\w\u3400-\u9fff]', '', value).casefold() for value in values if value.strip()]


def repetition_signals(source, target):
    source_parts, target_parts = sentences(source), sentences(target)
    allowed = max(Counter(p for p in source_parts if len(p) >= 8).values(), default=1)
    signals = []
    if any(len(p) >= 12 and len(re.findall(r'[\u3400-\u9fff]', p)) >= 8 and count > allowed
           for p, count in Counter(target_parts).items()):
        signals.append('repeated_sentence')
    source_near = any(difflib.SequenceMatcher(None, a, b, autojunk=False).ratio() >= .85
                      for i, a in enumerate(source_parts) for b in source_parts[i+1:]
                      if min(len(a), len(b)) >= 15)
    if not source_near and allowed == 1:
        for i, a in enumerate(target_parts):
            if any(min(len(a), len(b)) >= 16 and difflib.SequenceMatcher(None, a, b, autojunk=False).ratio() >= .82
                   for b in target_parts[i+1:]):
                signals.append('near_repeated_sentence')
                break
    compact = re.sub(r'[^\w\u3400-\u9fff]', '', re.sub(r'⟦\d+⟧', '', target))
    if len(compact) >= 50 and not source_near and allowed == 1:
        middle = len(compact) // 2
        size = difflib.SequenceMatcher(None, compact[:middle], compact[middle:], autojunk=False).find_longest_match().size
        if size >= 25 and size / len(compact) >= .12:
            signals.append('repeated_long_span')
    return signals
