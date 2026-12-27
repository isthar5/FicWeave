"""Text formats and source-language rules shared by CLI, web and audit."""
import re
from pathlib import Path

KANA = r'[\u3041-\u3096\u30a1-\u30fa\uff66-\uff9f]'
JAPANESE = r'[A-Za-z\u3400-\u9fff\u3041-\u3096\u30a1-\u30fa\uff66-\uff9f]'
SUPPORTED_SUFFIXES = {'.html', '.htm', '.xhtml', '.txt'}
SUPPORTED_ENCODINGS = {'utf-8-sig', 'utf-8', 'utf-16', 'gb18030', 'cp932', 'shift_jis'}


def canonical_language(value):
    mapping = {'en': 'English', 'english': 'English', '英语': 'English',
               'ja': 'Japanese', 'ja-jp': 'Japanese', 'japanese': 'Japanese', '日语': 'Japanese',
               'auto': 'auto', '自动': 'auto'}
    try:
        return mapping[value.casefold()]
    except (KeyError, AttributeError):
        raise ValueError('源语言请选择英语、日语或自动识别。') from None


def resolve_language(text, requested='auto'):
    requested = canonical_language(requested)
    if requested != 'auto':
        return requested
    clean = re.sub(r'https?://\S+|[\w.+-]+@[\w.-]+', '', text)
    kana, latin = len(re.findall(KANA, clean)), len(re.findall('[A-Za-z]', clean))
    return 'Japanese' if kana and (latin < 10 or kana > latin * 0.15) else 'English'


def translatable(text, language='English'):
    clean = re.sub(r'⟦\d+⟧|https?://\S+|[\w.+-]+@[\w.-]+', '', text)
    return bool(re.search(JAPANESE if language == 'Japanese' else '[A-Za-z]', clean))


def file_format(path):
    suffix = Path(path).suffix.lower()
    if suffix not in SUPPORTED_SUFFIXES:
        raise ValueError('目前支持 HTML / HTM / XHTML / TXT 文件。')
    return 'txt' if suffix == '.txt' else 'html'


def read_source(path, encoding='utf-8-sig'):
    if encoding not in SUPPORTED_ENCODINGS:
        raise ValueError('不支持此编码，请使用 UTF-8、UTF-16、GB18030 或 CP932。')
    with Path(path).open('r', encoding=encoding, newline='') as stream:
        source = stream.read()
    if '\x00' in source:
        raise ValueError('文件中含 NUL 字符，请检查编码，或确认文件是文本。')
    return source


class PlainTextDocument:
    """Each nonempty physical line is one unit; separators are kept verbatim."""
    format = 'txt'

    def __init__(self, source, source_language='English'):
        self.source_language = source_language
        self.parts = []
        self.scene_starts = set()
        new_scene = True
        for part in re.split(r'(\r\n|\r|\n)', source):
            if not part or part.isspace():
                self.parts.append(part)
            else:
                self.parts.append([('text', part)])
                if new_scene:
                    self.scene_starts.add(id(self.parts[-1]))
                new_scene = bool(re.fullmatch(r'\s*[*#—\-～·◆◇☆★]{3,}\s*', part))

    def runs(self):
        return [p for p in self.parts if isinstance(p, list)
                and translatable(''.join(v for _, v in p), self.source_language)]
