import codecs
import copy
import csv
import os
import re
import tempfile
import zipfile

import chardet
from lxml import etree
from opencc import OpenCC
import win32com.client as win32
import pythoncom


EXCEL_FILE_EXTENSIONS = ('.xls', '.xlsx', '.xlsm', '.xltx', '.xltm', '.csv')

_SPREADSHEET_NS = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
_THREADED_COMMENTS_NS = 'http://schemas.microsoft.com/office/spreadsheetml/2018/threadedcomments'
_X14_NS = 'http://schemas.microsoft.com/office/spreadsheetml/2009/9/main'
_XM_NS = 'http://schemas.microsoft.com/office/excel/2006/main'
_NS = {'x': _SPREADSHEET_NS, 'tc': _THREADED_COMMENTS_NS, 'x14': _X14_NS, 'xm': _XM_NS}
_XML_SPACE = '{http://www.w3.org/XML/1998/namespace}space'
_WORKSHEET_RE = re.compile(r'xl/worksheets/sheet[^/]*\.xml$')
_COMMENTS_RE = re.compile(r'xl/comments(?:[^/]*|/[^/]+)\.xml$')
_STANDALONE_RE = re.compile(br'standalone\s*=\s*([\"\'])(yes|no)\1', re.IGNORECASE)
_THREADED_COMMENTS_RE = re.compile(r'xl/threadedComments/[^/]+\.xml$', re.IGNORECASE)
_BOM_ENCODINGS = (
    (codecs.BOM_UTF32_LE, 'utf-32-le'),
    (codecs.BOM_UTF32_BE, 'utf-32-be'),
    (codecs.BOM_UTF8, 'utf-8-sig'),
    (codecs.BOM_UTF16_LE, 'utf-16-le'),
    (codecs.BOM_UTF16_BE, 'utf-16-be'),
)


def convert_xls_to_xlsm(input_path, output_folder, log_callback=None, is_cancelled_callback=None):
    """通过 Excel 或 WPS 将旧版 XLS 另存为 XLSM。"""
    def log(message):
        if log_callback:
            log_callback(message)

    pythoncom.CoInitialize()
    workbook = None
    excel_app = None
    try:
        if is_cancelled_callback and is_cancelled_callback():
            return False
        if not os.path.isfile(input_path) or not input_path.lower().endswith('.xls'):
            log(f'错误：输入路径不是有效的 XLS 文件 - {input_path}')
            return False

        os.makedirs(output_folder, exist_ok=True)
        log(f'正在将 XLS 另存为 XLSM: {os.path.basename(input_path)}')
        errors = []
        for prog_id, application_name in (('Excel.Application', 'Microsoft Excel'),
                                          ('ket.Application', 'WPS Office')):
            try:
                excel_app = win32.DispatchEx(prog_id)
                log(f'使用{application_name}打开 XLS 文件')
                break
            except Exception as error:
                errors.append(f'{application_name}: {error}')
        if excel_app is None:
            log('错误：未找到 Microsoft Excel 或 WPS Office，无法转换 XLS 文件')
            for error in errors:
                log(error)
            return False

        for attribute, value in (('Visible', False), ('DisplayAlerts', 0),
                                 ('AskToUpdateLinks', False), ('EnableEvents', False),
                                 ('AutomationSecurity', 3)):
            try:
                setattr(excel_app, attribute, value)
            except Exception:
                pass

        if is_cancelled_callback and is_cancelled_callback():
            return False
        workbook = excel_app.Workbooks.Open(os.path.abspath(input_path), UpdateLinks=0, ReadOnly=True)
        if is_cancelled_callback and is_cancelled_callback():
            return False

        output_path = os.path.join(os.path.abspath(output_folder), os.path.basename(input_path) + '.xlsm')
        workbook.SaveAs(output_path, FileFormat=52)
        log(f'XLS 另存为 XLSM 成功: {output_path}')
        return output_path
    except Exception as error:
        log(f'转换 XLS 文件 {input_path} 时出错: {error}')
        return False
    finally:
        if workbook is not None:
            try:
                workbook.Close(SaveChanges=False)
            except Exception:
                pass
        if excel_app is not None:
            try:
                excel_app.Quit()
            except Exception:
                pass
        pythoncom.CoUninitialize()


def _decode_csv(raw, force_encoding=None):
    if force_encoding:
        normalized = force_encoding.lower().replace('_', '-')
        if normalized == 'utf8':
            normalized = 'utf-8'
        for bom, encoding in _BOM_ENCODINGS:
            if raw.startswith(bom):
                base_encoding = encoding.rsplit('-', 1)[0]
                if normalized in (encoding, base_encoding):
                    return raw[len(bom):].decode(encoding), encoding
                break
        text = raw.decode(force_encoding)
        if text.startswith('\ufeff'):
            text = text[1:]
        return text, force_encoding

    for bom, encoding in _BOM_ENCODINGS:
        if raw.startswith(bom):
            return raw[len(bom):].decode(encoding), encoding

    try:
        return raw.decode('utf-8'), 'utf-8'
    except UnicodeDecodeError:
        pass

    detection = chardet.detect(raw)
    detected = detection.get('encoding')
    candidates = (detected, 'gb18030', 'cp950') if detection.get('confidence', 0) >= 0.7 else (
        'gb18030', 'cp950', detected)
    attempted = set()
    for encoding in candidates:
        if not encoding or encoding.lower() in attempted:
            continue
        attempted.add(encoding.lower())
        try:
            return raw.decode(encoding), encoding
        except (UnicodeDecodeError, LookupError):
            continue
    raise ValueError('无法识别 CSV 编码，请在设置中强制指定编码')


def _encode_csv(text, encoding):
    bom_encodings = {
        'utf-8-sig': (codecs.BOM_UTF8, 'utf-8'),
        'utf-16-le': (codecs.BOM_UTF16_LE, 'utf-16-le'),
        'utf-16-be': (codecs.BOM_UTF16_BE, 'utf-16-be'),
        'utf-32-le': (codecs.BOM_UTF32_LE, 'utf-32-le'),
        'utf-32-be': (codecs.BOM_UTF32_BE, 'utf-32-be'),
    }
    bom, body_encoding = bom_encodings.get(encoding.lower(), (b'', encoding))
    return bom + text.encode(body_encoding)


def _detect_csv_delimiter(text):
    try:
        delimiter = csv.Sniffer().sniff(text[:65536], delimiters=',;\t|').delimiter
    except csv.Error:
        return ','

    in_quotes = False
    index = 0
    while index < len(text):
        char = text[index]
        if char == '"':
            if in_quotes and index + 1 < len(text) and text[index + 1] == '"':
                index += 2
                continue
            in_quotes = not in_quotes
        elif char == delimiter and not in_quotes:
            return delimiter
        index += 1
    return ','


class ExcelConverter:
    def __init__(self, conversion_type, log_callback=None, is_cancelled_callback=None):
        self.cc = OpenCC(conversion_type)
        self.log_callback = log_callback
        self.is_cancelled_callback = is_cancelled_callback

    def log(self, message):
        if self.log_callback:
            self.log_callback(message)

    def _check_cancelled(self):
        if self.is_cancelled_callback and self.is_cancelled_callback():
            raise InterruptedError

    def _split_converted(self, texts, full_text, converted):
        if len(texts) == 1:
            return [converted]

        # 前缀边界必须单调钳制，避免长短映射造成文本丢失或重复。
        bounds = [0]
        position = 0
        for text in texts:
            position += len(text)
            converted_position = len(self.cc.convert(full_text[:position]))
            bounds.append(min(max(converted_position, bounds[-1]), len(converted)))
        return [converted[bounds[i]:bounds[i + 1]] for i in range(len(texts))]

    def _convert_nodes(self, nodes):
        nodes = [node for node in nodes
                 if not node.xpath('ancestor::x:rPh', namespaces=_NS)]
        if not nodes:
            return 0

        texts = [node.text or '' for node in nodes]
        full_text = ''.join(texts)
        if not full_text:
            return 0
        converted = self.cc.convert(full_text)
        if converted == full_text:
            return 0

        for node, text in zip(nodes, self._split_converted(texts, full_text, converted)):
            node.text = text
            if text[:1].isspace() or text[-1:].isspace():
                node.set(_XML_SPACE, 'preserve')
        return 1

    @staticmethod
    def _is_indirect_call(text, paren_index):
        head = text[:paren_index].rstrip()
        if not head.upper().endswith('INDIRECT'):
            return False
        before = head[-9:-8]
        return not (before and (before.isalnum() or before in '_.'))

    def _convert_formula_literals(self, text):
        if not text or '"' not in text:
            return text

        output = []
        cursor = index = 0
        # 括号栈：每层括号是否位于 INDIRECT(...) 之内。INDIRECT 的字符串参数是
        # 引用（工作表名、定义名称），而这些名称不会被转换，改字后引用即失效
        in_indirect = []
        while index < len(text):
            char = text[index]
            if char == "'":
                # 带引号的工作表名（如 '数据 (1)'!A1）：其中的括号、双引号不参与解析
                index += 1
                while index < len(text):
                    if text[index] == "'":
                        if text[index + 1:index + 2] != "'":
                            break
                        index += 1
                    index += 1
                index += 1
                continue
            if char == '(':
                in_indirect.append((in_indirect[-1] if in_indirect else False)
                                   or self._is_indirect_call(text, index))
                index += 1
                continue
            if char == ')':
                if in_indirect:
                    in_indirect.pop()
                index += 1
                continue
            if char != '"':
                index += 1
                continue

            output.append(text[cursor:index])
            start = index
            index += 1
            closed = False
            while index < len(text):
                if text[index] == '"':
                    if index + 1 < len(text) and text[index + 1] == '"':
                        index += 2
                        continue
                    index += 1
                    closed = True
                    break
                index += 1
            if not closed:
                output.append(text[start:])
                return ''.join(output)

            literal = text[start:index]
            if in_indirect and in_indirect[-1]:
                output.append(literal)
            else:
                output.append(self.cc.convert(literal))
            cursor = index

        output.append(text[cursor:])
        return ''.join(output)

    def _convert_worksheet_rules(self, root):
        changes = {'validation': 0, 'conditional': 0}
        validations = root.xpath(
            './/x:dataValidation[@type="list"]/x:formula1 | '
            './/x14:dataValidation[@type="list"]/x14:formula1/xm:f',
            namespaces=_NS)
        for index, formula in enumerate(validations, 1):
            if index % 100 == 0:
                self._check_cancelled()
            original = formula.text or ''
            converted = self._convert_formula_literals(original)
            if converted != original:
                formula.text = converted
                changes['validation'] += 1

        rules = root.xpath('.//x:cfRule | .//x14:cfRule', namespaces=_NS)
        for index, rule in enumerate(rules, 1):
            if index % 100 == 0:
                self._check_cancelled()
            changed = False
            original = rule.get('text')
            if original:
                converted = self.cc.convert(original)
                if converted != original:
                    rule.set('text', converted)
                    changed = True

            for formula in rule.xpath('./x:formula | ./xm:f', namespaces=_NS):
                original = formula.text or ''
                converted = self._convert_formula_literals(original)
                if converted != original:
                    formula.text = converted
                    changed = True
            if changed:
                changes['conditional'] += 1
        return changes

    def _add_name_aliases(self, root):
        """
        为转换后名称有变化的定义名称各补一个内容相同的别名，返回新增数量。

        联动下拉等写法用 INDIRECT(单元格) 把单元格里的文字当作名称来引用；
        单元格文字会被转换，名称若只有原文，引用即失效。不直接改名：公式、
        图表、透视表等处对名称的引用都得同步改写，漏掉一处就是 #NAME?。
        保留原名、另加别名，原有引用和转换后的文字都能解析。
        """
        names = root.xpath('./x:definedNames/x:definedName', namespaces=_NS)
        # 名称不区分大小写；工作表级名称（localSheetId）与工作簿级名称各自独立
        taken = {((node.get('name') or '').lower(), node.get('localSheetId'))
                 for node in names}
        added = 0
        for index, node in enumerate(names, 1):
            if index % 100 == 0:
                self._check_cancelled()
            name = node.get('name') or ''
            converted = self.cc.convert(name)
            key = (converted.lower(), node.get('localSheetId'))
            if converted == name or key in taken:
                continue
            alias = copy.deepcopy(node)
            alias.tail = None
            alias.set('name', converted)
            node.addnext(alias)
            taken.add(key)
            added += 1
        return added

    def _convert_xml(self, raw, entry_name):
        parser = etree.XMLParser(resolve_entities=False, no_network=True, remove_blank_text=False)
        root = etree.fromstring(raw, parser)

        if entry_name == 'xl/workbook.xml':
            changes = {'names': self._add_name_aliases(root)}
            if not changes['names']:
                return raw, changes
        else:
            if entry_name == 'xl/sharedStrings.xml':
                containers = root.xpath('./x:si', namespaces=_NS)
                category = 'shared'
                xpath = './/x:t'
            elif _WORKSHEET_RE.fullmatch(entry_name):
                containers = root.xpath('.//x:c[@t="inlineStr" and not(x:f)]/x:is', namespaces=_NS)
                category = 'inline'
                xpath = './/x:t'
            elif _COMMENTS_RE.fullmatch(entry_name):
                containers = root.xpath('.//x:comment/x:text', namespaces=_NS)
                category = 'comments'
                xpath = './/x:t'
            else:
                containers = root.xpath('.//tc:threadedComment', namespaces=_NS)
                category = 'comments'
                xpath = './tc:text'

            changed = 0
            for index, container in enumerate(containers, 1):
                if index % 100 == 0:
                    self._check_cancelled()
                changed += self._convert_nodes(container.xpath(xpath, namespaces=_NS))

            changes = {category: changed}
            if category == 'inline':
                changes.update(self._convert_worksheet_rules(root))

        declaration = raw.lstrip().startswith(b'<?xml')
        standalone_match = _STANDALONE_RE.search(raw[:256]) if declaration else None
        standalone = None
        if standalone_match:
            standalone = standalone_match.group(2).lower() == b'yes'
        data = etree.tostring(root, encoding='UTF-8', xml_declaration=declaration,
                              standalone=standalone, pretty_print=False)
        return data, changes

    @staticmethod
    def _target_category(entry_name):
        if (entry_name in ('xl/sharedStrings.xml', 'xl/workbook.xml')
                or _WORKSHEET_RE.fullmatch(entry_name)):
            return True
        if _COMMENTS_RE.fullmatch(entry_name):
            return True
        return _THREADED_COMMENTS_RE.fullmatch(entry_name) is not None

    def _convert_csv_field(self, raw):
        prefix = suffix = ''
        content = raw
        quoted = re.fullmatch(r'(\s*)"(.*)"(\s*)', raw, flags=re.DOTALL)
        if quoted:
            prefix = quoted.group(1) + '"'
            content = quoted.group(2)
            suffix = '"' + quoted.group(3)
        if content.lstrip().startswith('='):
            return raw, False, True
        converted = self.cc.convert(content)
        return prefix + converted + suffix, converted != content, False

    def _convert_csv_text(self, text):
        delimiter = _detect_csv_delimiter(text)
        self.log('CSV 分隔符: {}'.format({'\t': '制表符'}.get(delimiter, delimiter)))
        output = []
        field_start = 0
        field_count = changed = skipped_formulas = 0
        in_quotes = False
        index = 0

        def append_field(end):
            nonlocal field_count, changed, skipped_formulas
            converted, field_changed, formula = self._convert_csv_field(text[field_start:end])
            output.append(converted)
            field_count += 1
            changed += int(field_changed)
            skipped_formulas += int(formula)
            if field_count % 100 == 0:
                self._check_cancelled()

        while index < len(text):
            char = text[index]
            if in_quotes:
                if char == '"':
                    if index + 1 < len(text) and text[index + 1] == '"':
                        index += 2
                        continue
                    in_quotes = False
            elif char == '"' and not text[field_start:index].strip():
                in_quotes = True
            elif char == delimiter:
                append_field(index)
                output.append(delimiter)
                index += 1
                field_start = index
                continue
            elif char in '\r\n':
                append_field(index)
                if char == '\r' and index + 1 < len(text) and text[index + 1] == '\n':
                    output.append('\r\n')
                    index += 2
                else:
                    output.append(char)
                    index += 1
                field_start = index
                continue
            index += 1

        if field_start < len(text) or (field_start > 0 and text[field_start - 1] == delimiter):
            append_field(len(text))
        self.log(f'CSV 转换完成：{changed} 个字段发生转换，保留 {skipped_formulas} 个公式字段')
        return ''.join(output)

    def convert_csv_file(self, input_path, output_path, force_encoding=None):
        self._check_cancelled()
        with open(input_path, 'rb') as source:
            raw = source.read()
        text, encoding = _decode_csv(raw, force_encoding)
        self.log(f'CSV 编码: {encoding}')
        converted = self._convert_csv_text(text)
        self._check_cancelled()
        try:
            data = _encode_csv(converted, encoding)
        except UnicodeEncodeError:
            data = codecs.BOM_UTF8 + converted.encode('utf-8')
            self.log('原编码无法表示全部转换结果，已改用 UTF-8 BOM 保存')

        output_dir = os.path.dirname(os.path.abspath(output_path))
        fd, temp_path = tempfile.mkstemp(prefix='.csv_convert_', dir=output_dir)
        os.close(fd)
        try:
            with open(temp_path, 'wb') as target:
                target.write(data)
            self._check_cancelled()
            os.replace(temp_path, output_path)
            temp_path = None
        finally:
            if temp_path and os.path.exists(temp_path):
                os.remove(temp_path)
        return output_path

    def convert_file(self, input_path, output_path):
        stats = {'shared': 0, 'inline': 0, 'comments': 0, 'validation': 0, 'conditional': 0,
                 'names': 0}
        output_dir = os.path.dirname(os.path.abspath(output_path))
        fd, temp_path = tempfile.mkstemp(prefix='.excel_convert_', dir=output_dir)
        os.close(fd)
        try:
            with zipfile.ZipFile(input_path, 'r') as source, zipfile.ZipFile(temp_path, 'w') as target:
                target.comment = source.comment
                names = set(source.namelist())
                if not {'[Content_Types].xml', 'xl/workbook.xml'}.issubset(names):
                    raise ValueError('文件缺少 Excel 工作簿必需的 OOXML 部件')

                for info in source.infolist():
                    self._check_cancelled()
                    data = source.read(info)
                    if self._target_category(info.filename):
                        data, changes = self._convert_xml(data, info.filename)
                        for category, changed in changes.items():
                            stats[category] += changed
                    target.writestr(info, data)

            self._check_cancelled()
            os.replace(temp_path, output_path)
            temp_path = None
        finally:
            if temp_path and os.path.exists(temp_path):
                os.remove(temp_path)

        self.log('Excel 文本转换完成：共享文本 {} 项、内联单元格 {} 项、批注 {} 项、'
                 '数据验证 {} 项、条件格式 {} 项、定义名称别名 {} 项'.format(
                     stats['shared'], stats['inline'], stats['comments'],
                     stats['validation'], stats['conditional'], stats['names']))
        return output_path


def convert_excel_file(input_path, output_folder, conversion_type, log_callback=None,
                       is_cancelled_callback=None, keep_original_name=False, force_encoding=None):
    """转换 OOXML Excel 工作簿或 CSV 文件。"""
    def log(message):
        if log_callback:
            log_callback(message)

    extension = os.path.splitext(input_path)[1].lower()
    if not os.path.isfile(input_path):
        log(f'错误：文件不存在 - {input_path}')
        return False
    if extension not in EXCEL_FILE_EXTENSIONS:
        log('错误：Excel/CSV 转换仅支持 xlsx、xlsm、xltx、xltm、csv；旧版 xls 请先另存为 xlsx')
        return False
    if extension == '.xls':
        log('错误：旧版 .xls 请先调用 convert_xls_to_xlsm 转换为 .xlsm')
        return False
    if extension != '.csv' and not zipfile.is_zipfile(input_path):
        log('错误：不是有效的 OOXML Excel 文件，文件可能损坏、加密或实际为旧版 xls 格式')
        return False

    output_name = os.path.basename(input_path) if keep_original_name else f'convert_{os.path.basename(input_path)}'
    output_path = os.path.abspath(os.path.join(output_folder, output_name))
    if os.path.normcase(os.path.abspath(input_path)) == os.path.normcase(output_path):
        log('错误：输出路径不能与源文件相同')
        return False

    try:
        os.makedirs(output_folder, exist_ok=True)
        if is_cancelled_callback and is_cancelled_callback():
            return False

        log(f'正在处理 {"CSV" if extension == ".csv" else "Excel"} 文件: {os.path.basename(input_path)}')
        converter = ExcelConverter(conversion_type, log_callback, is_cancelled_callback)
        if extension == '.csv':
            result = converter.convert_csv_file(input_path, output_path, force_encoding)
        else:
            result = converter.convert_file(input_path, output_path)
        log(f'已保存: {result}')
        return result
    except InterruptedError:
        log('Excel/CSV 转换已取消')
        return False
    except Exception as error:
        log(f'处理 Excel/CSV 文件 {input_path} 时出错: {error}')
        return False
