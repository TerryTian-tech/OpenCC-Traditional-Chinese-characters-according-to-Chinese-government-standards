import codecs
import html
import os
import traceback
from html.parser import HTMLParser

from opencc import OpenCC

from text_converter import _convert_text_segments, detect_encoding

HTML_FILE_EXTENSIONS = ('.html', '.htm')

_SKIP_TAGS = {'script', 'style', 'svg', 'math'}
_CONTEXT_BREAK_TAGS = {
    'address', 'article', 'aside', 'blockquote', 'body', 'br', 'button',
    'caption', 'dd', 'details', 'dialog', 'div', 'dl', 'dt', 'fieldset',
    'figcaption', 'figure', 'footer', 'form', 'h1', 'h2', 'h3', 'h4', 'h5',
    'h6', 'head', 'header', 'hgroup', 'hr', 'html', 'li', 'main', 'math',
    'menu', 'nav', 'ol', 'optgroup', 'option', 'p', 'pre', 'search',
    'section', 'select', 'summary', 'svg', 'table', 'tbody', 'td',
    'textarea', 'tfoot', 'th', 'thead', 'title', 'tr', 'ul'
}
_CONVERT_ATTRIBUTES = {'alt', 'title', 'placeholder', 'aria-label'}
_RCDATA_TAGS = {'textarea', 'title'}
_FEED_CHUNK_SIZE = 64 * 1024


class _ConversionCancelled(Exception):
    pass


def _iter_attribute_values(raw_tag):
    i = 1
    length = len(raw_tag)
    while i < length and not raw_tag[i].isspace() and raw_tag[i] not in '>':
        i += 1

    while i < length:
        while i < length and raw_tag[i].isspace():
            i += 1
        if i >= length or raw_tag[i] in '>/':
            break

        name_start = i
        while i < length and not raw_tag[i].isspace() and raw_tag[i] not in '=/>':
            i += 1
        name = raw_tag[name_start:i].lower()

        while i < length and raw_tag[i].isspace():
            i += 1
        if i >= length or raw_tag[i] != '=':
            continue

        i += 1
        while i < length and raw_tag[i].isspace():
            i += 1
        if i >= length:
            break

        if raw_tag[i] in ('"', "'"):
            quote = raw_tag[i]
            value_start = i + 1
            value_end = raw_tag.find(quote, value_start)
            if value_end < 0:
                break
            i = value_end + 1
        else:
            value_start = i
            while i < length and not raw_tag[i].isspace() and raw_tag[i] != '>':
                i += 1
            value_end = i

        if value_end > value_start:
            yield name, value_start, value_end


class _HTMLSourceParser(HTMLParser):
    def __init__(self, source):
        super().__init__(convert_charrefs=False)
        self.source = source
        self.text_spans = []
        self.attribute_spans = []
        self.skip_stack = []
        self.context_id = 0
        self.line_offsets = [0]
        self.line_offsets.extend(i + 1 for i, char in enumerate(source) if char == '\n')

    def _offset(self):
        line, column = self.getpos()
        return self.line_offsets[line - 1] + column

    def _add_text_span(self, start, end):
        raw = self.source[start:end]
        self.text_spans.append((start, end, html.unescape(raw), self.context_id))

    def _collect_attributes(self, tag, attrs):
        raw_tag = self.get_starttag_text()
        tag_start = self._offset()
        attr_values = {name: value or '' for name, value in attrs}
        input_type = attr_values.get('type', '').lower()
        meta_name = attr_values.get('name', '').lower()
        meta_property = attr_values.get('property', '').lower()
        convert_value = tag == 'input' and input_type in {'button', 'submit', 'reset'}
        convert_label = tag == 'optgroup'
        convert_content = tag == 'meta' and (
            meta_name in {'description', 'keywords'}
            or meta_property in {'og:title', 'og:description', 'og:site_name'}
        )

        for name, start, end in _iter_attribute_values(raw_tag):
            if (name in _CONVERT_ATTRIBUTES
                    or name == 'value' and convert_value
                    or name == 'label' and convert_label
                    or name == 'content' and convert_content):
                self.attribute_spans.append((tag_start + start, tag_start + end))

    def handle_starttag(self, tag, attrs):
        if self.skip_stack:
            if tag in _SKIP_TAGS:
                self.skip_stack.append(tag)
            return
        if tag in _CONTEXT_BREAK_TAGS:
            self.context_id += 1
        if tag in _SKIP_TAGS:
            self.skip_stack.append(tag)
            return
        self._collect_attributes(tag, attrs)
        # 旧版 HTMLParser 不会自动识别 title/textarea 的 RCDATA。
        if tag in _RCDATA_TAGS and tag not in getattr(self, 'RCDATA_CONTENT_ELEMENTS', ()):
            self.set_cdata_mode(tag)

    def handle_startendtag(self, tag, attrs):
        if not self.skip_stack:
            if tag in _CONTEXT_BREAK_TAGS:
                self.context_id += 1
            if tag not in _SKIP_TAGS:
                self._collect_attributes(tag, attrs)

    def handle_endtag(self, tag):
        if self.skip_stack:
            if tag not in self.skip_stack:
                return
            while self.skip_stack:
                current = self.skip_stack.pop()
                if current == tag:
                    break
            if not self.skip_stack and tag in _CONTEXT_BREAK_TAGS:
                self.context_id += 1
            return
        if tag in _CONTEXT_BREAK_TAGS:
            self.context_id += 1

    def handle_data(self, data):
        if not self.skip_stack and data:
            start = self._offset()
            self._add_text_span(start, start + len(data))

    def handle_entityref(self, name):
        if not self.skip_stack:
            start = self._offset()
            end = start + len(name) + 1
            if self.source[end:end + 1] == ';':
                end += 1
            self._add_text_span(start, end)

    def handle_charref(self, name):
        if not self.skip_stack:
            start = self._offset()
            end = start + len(name) + 2
            if self.source[end:end + 1] == ';':
                end += 1
            self._add_text_span(start, end)


def _convert_html(source, cc, is_cancelled_callback=None):
    def check_cancelled():
        if is_cancelled_callback and is_cancelled_callback():
            raise _ConversionCancelled()

    check_cancelled()
    parser = _HTMLSourceParser(source)
    for offset in range(0, len(source), _FEED_CHUNK_SIZE):
        parser.feed(source[offset:offset + _FEED_CHUNK_SIZE])
        check_cancelled()
    parser.close()
    check_cancelled()

    replacements = []
    text_groups = []
    for span in parser.text_spans:
        if not text_groups or span[3] != text_groups[-1][0][3]:
            text_groups.append([])
        text_groups[-1].append(span)

    for group_index, spans in enumerate(text_groups):
        if group_index % 64 == 0:
            check_cancelled()
        converted_texts = _convert_text_segments(
            cc, [span[2] for span in spans]
        )
        for (start, end, original, _), converted in zip(spans, converted_texts):
            if converted != original:
                replacements.append((start, end, html.escape(converted, quote=False)))

    for attribute_index, (start, end) in enumerate(parser.attribute_spans):
        if attribute_index % 64 == 0:
            check_cancelled()
        original = html.unescape(source[start:end])
        converted = cc.convert(original)
        if converted != original:
            replacement = html.escape(converted, quote=True)
            quoted = (0 < start and end < len(source)
                      and source[start - 1] in '"\'' and source[end] == source[start - 1])
            if not quoted:
                # 无引号属性值解码后可能含空白、= 等字符，原样写回会截断属性值，
                # 余下部分被解析成新的属性；补上引号
                replacement = '"' + replacement + '"'
            replacements.append((start, end, replacement))

    check_cancelled()
    parts = []
    previous_end = 0
    for start, end, replacement in sorted(replacements):
        if start < previous_end or start < 0 or end < start or end > len(source):
            raise ValueError('HTML 文本替换区间重叠或越界')
        parts.append(source[previous_end:start])
        parts.append(replacement)
        previous_end = end
    parts.append(source[previous_end:])
    return ''.join(parts)


def convert_html_file(input_path, output_folder, conversion_type, log_callback=None,
                      is_cancelled_callback=None, force_encoding=None,
                      keep_original_name=False):
    """转换 HTML 可见文本及常见可见属性，保留原始标签排版和文件编码。"""
    def log(message):
        if log_callback:
            log_callback(message)

    try:
        if is_cancelled_callback and is_cancelled_callback():
            return False
        if not os.path.exists(input_path):
            log(f"错误：文件不存在 - {input_path}")
            return False
        if not os.path.exists(output_folder):
            os.makedirs(output_folder)

        log(f"正在处理HTML文件: {os.path.basename(input_path)}")
        with open(input_path, 'rb') as file:
            raw = file.read()

        encoding = detect_encoding(input_path, log_callback, force_encoding)
        if not force_encoding and raw.startswith(codecs.BOM_UTF8):
            encoding = 'utf-8-sig'
        log(f"最终使用的编码: {encoding}")
        source = raw.decode(encoding)

        if is_cancelled_callback and is_cancelled_callback():
            return False
        cc = OpenCC(conversion_type)
        converted = _convert_html(source, cc, is_cancelled_callback)
        if is_cancelled_callback and is_cancelled_callback():
            return False

        output_filename = (os.path.basename(input_path) if keep_original_name
                           else f"convert_{os.path.basename(input_path)}")
        output_path = os.path.join(output_folder, output_filename)
        output = converted.encode(encoding, errors='xmlcharrefreplace')
        with open(output_path, 'wb') as file:
            file.write(output)

        log(f"已保存: {output_path}")
        return output_path
    except _ConversionCancelled:
        return False
    except Exception:
        log(f"处理HTML文件 {input_path} 时出错:\n{traceback.format_exc()}")
        return False
