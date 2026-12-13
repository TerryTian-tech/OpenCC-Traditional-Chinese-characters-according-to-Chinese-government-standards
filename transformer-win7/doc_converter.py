import os
import re
import tempfile
import shutil
import zipfile
import win32com.client as win32
import pythoncom

from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.text.run import Run
from opencc import OpenCC
from docx.shared import Pt, RGBColor

from text_converter import detect_encoding, safe_read_file


def convert_doc_to_docx(input_path, output_folder, log_callback=None, is_cancelled_callback=None):
    """
    将DOC文件转换为DOCX文件
    :param input_path: 输入的DOC文件路径
    :param output_folder: 输出文件夹路径
    :param log_callback: 日志回调函数
    :param is_cancelled_callback: 取消检查回调函数
    :return: 转换后的DOCX文件路径或False
    """
    def log(msg):
        if log_callback:
            log_callback(msg)

    pythoncom.CoInitialize()
    try:
        # 检查是否已取消
        if is_cancelled_callback and is_cancelled_callback():
            return False

        if not os.path.exists(input_path):
            log(f"错误：文件不存在 - {input_path}")
            return False

        if not os.path.exists(output_folder):
            os.makedirs(output_folder)
            log(f"创建输出目录: {output_folder}")

        log(f"正在转换DOC文件: {os.path.basename(input_path)}")

        # 尝试使用Word.Application，如果失败则使用wps.Application
        word_app = None
        try:
            # 尝试使用Microsoft Word
            log("尝试使用Microsoft Word...")
            word_app = win32.gencache.EnsureDispatch('Word.Application')
        except Exception as word_error:
            log(f"Microsoft Word不可用: {str(word_error)}")
            try:
                # 尝试使用WPS
                log("尝试使用WPS Office...")
                word_app = win32.gencache.EnsureDispatch('kwps.Application')
            except Exception as wps_error:
                log(f"WPS Office也不可用: {str(wps_error)}")
                log("错误：未找到Microsoft Word或WPS Office，无法转换DOC文件")
                return False

        if word_app is None:
            log("错误：无法创建应用程序对象")
            return False

        word_app.Visible = False  # 不显示应用程序界面
        try:
            # 抑制模态对话框（格式转换/只读提示等），避免 COM 调用永久阻塞
            word_app.DisplayAlerts = 0
        except Exception:
            pass
        try:
            # 经 COM 打开文档时宏安全级别默认为“低”（与界面里的宏设置无关），
            # 打开前强制禁用宏：3 = msoAutomationSecurityForceDisable
            word_app.AutomationSecurity = 3
        except Exception as sec_error:
            log(f"警告：未能在打开前禁用宏（{sec_error}），请勿转换来源不可信的DOC文件")

        try:
            # 检查是否已取消（Quit 统一由 finally 处理）
            if is_cancelled_callback and is_cancelled_callback():
                return False

            # 打开DOC文件
            log("正在打开DOC文件...")
            doc = word_app.Documents.Open(input_path)

            # 检查是否已取消
            if is_cancelled_callback and is_cancelled_callback():
                doc.Close()
                return False

            # 生成输出文件名（a.doc → a.doc.docx：追加而非替换扩展名，
            # 使最终输出 convert_a.doc.docx 不与同文件夹 a.docx 的输出互相覆盖）
            filename = os.path.basename(input_path)
            docx_filename = filename + ".docx"
            output_path = os.path.join(output_folder, docx_filename)

            # 保存为DOCX格式
            log("正在保存为DOCX格式...")
            doc.SaveAs(output_path, FileFormat=16)  # 16代表docx格式
            doc.Close()

            # 记录使用的应用程序类型
            app_type = "Microsoft Word" if "Word" in str(type(word_app)) else "WPS Office"
            log(f"使用{app_type}成功转换为DOCX文件: {output_path}")
            return output_path

        except Exception as e:
            log(f"转换DOC文件时出错: {str(e)}")
            return False

        finally:
            # 确保应用程序被关闭
            try:
                word_app.Quit()
            except Exception:
                pass

    except Exception as e:
        log(f"处理DOC文件 {input_path} 时出错: {str(e)}")
        return False
    finally:
        pythoncom.CoUninitialize()


class DocxTraditionalSimplifiedConverter:
    def __init__(self, log_callback, is_cancelled_callback, config='t2gov', preserve_format=True, convert_footnotes=True):
        """
        初始化转换器
        - 't2gov': 繁体转规范繁体
        - 't2new': 繁体旧字形转新字形，但保留异体字不转换
        - 't2gov_keep_simp': 繁体转规范繁体，但保留文档内原有简体字
        - 't2new_keep_simp': 繁体旧字形转新字形，但保留文档内原有简体字和异体字
        - 't2s': 繁体转简体
        - 'v2s': 只将异体字转为简体字
        - 's2t': 简体转规范繁体
        """
        self.log_callback = log_callback
        self.is_cancelled_callback = is_cancelled_callback
        self.cc = OpenCC(config)
        self.config = config
        self.preserve_format = preserve_format
        self.convert_footnotes = convert_footnotes

    def log(self, msg):
        if self.log_callback:
            self.log_callback(msg)

    def convert_text(self, text):
        """转换文本内容"""
        if text and isinstance(text, str):
            return self.cc.convert(text)
        return text

    # <w:t> 文本标签（含带属性形式）；DOTALL 使含换行的文本也能匹配
    _WT_TEXT_RE = re.compile(r'(<w:t(?:\s[^>]*)?>)(.*?)(</w:t>)', re.DOTALL)
    # 文本框内容块（AlternateContent 的 Choice 与 Fallback 中会重复出现，转换幂等）
    _TXBX_RE = re.compile(r'(<w:txbxContent(?:\s[^>]*)?>)(.*?)(</w:txbxContent>)', re.DOTALL)
    # 脚注/尾注块：块内所有 <w:t> 同属一条完整脚注文本，拼接转换保有词上下文
    _WT_BLOCK_RE = re.compile(r'(<w:(?:footnote|endnote)\b[^>]*>)(.*?)(</w:(?:footnote|endnote)>)', re.DOTALL)

    def _convert_aux_content_via_zip(self, input_path, output_path):
        """
        通过直接操作docx文件（zip格式）转换 python-docx 阶段覆盖不到的内容：

        - 文本框（w:txbxContent）内的文字：始终转换
        - 脚注/尾注（footnotes.xml / endnotes.xml）：按 convert_footnotes 设置
        - 批注（comments.xml）：不转换

        直接修改XML而不做解析-重写，完全保留原始 XML 结构。
        """
        try:
            # 检查是否已取消
            if self.is_cancelled_callback and self.is_cancelled_callback():
                return False

            # 创建临时目录
            with tempfile.TemporaryDirectory() as temp_dir:
                # 检查是否已取消
                if self.is_cancelled_callback and self.is_cancelled_callback():
                    return False

                # 解压docx文件
                with zipfile.ZipFile(input_path, 'r') as zip_ref:
                    zip_ref.extractall(temp_dir)

                # 检查是否已取消
                if self.is_cancelled_callback and self.is_cancelled_callback():
                    return False

                # 转换脚注XML文件
                if self.convert_footnotes:
                    footnotes_path = os.path.join(temp_dir, 'word', 'footnotes.xml')
                    if os.path.exists(footnotes_path):
                        self._convert_xml_file(footnotes_path)
                        self.log("已转换脚注内容")
                    else:
                        self.log("文档中没有脚注")

                    # 检查是否已取消
                    if self.is_cancelled_callback and self.is_cancelled_callback():
                        return False

                    # 转换尾注XML文件（如果有）
                    endnotes_path = os.path.join(temp_dir, 'word', 'endnotes.xml')
                    if os.path.exists(endnotes_path):
                        self._convert_xml_file(endnotes_path)
                        self.log("已转换尾注内容")
                else:
                    self.log("跳过脚注和尾注转换")

                # 转换文本框内容（正文/页眉/页脚/脚注/尾注中的 w:txbxContent）
                word_dir = os.path.join(temp_dir, 'word')
                if os.path.isdir(word_dir):
                    txbx_files = [
                        f for f in os.listdir(word_dir)
                        if f == 'document.xml'
                        or f.startswith(('header', 'footer'))
                        or f in ('footnotes.xml', 'endnotes.xml')
                    ]
                    txbx_count = sum(
                        1 for f in sorted(txbx_files)
                        if self._convert_textboxes_in_xml(os.path.join(word_dir, f))
                    )
                    if txbx_count:
                        self.log(f"已转换 {txbx_count} 个部件中的文本框内容")

                # 检查是否已取消
                if self.is_cancelled_callback and self.is_cancelled_callback():
                    return False

                # 重新压缩为docx文件
                with zipfile.ZipFile(output_path, 'w', zipfile.ZIP_DEFLATED) as zipf:
                    for root, dirs, files in os.walk(temp_dir):
                        for file in files:
                            file_path = os.path.join(root, file)
                            # 计算在zip中的相对路径
                            arcname = os.path.relpath(file_path, temp_dir)
                            zipf.write(file_path, arcname)

                return True

        except Exception as e:
            self.log(f"zip级内容转换出错: {e}")
            return False

    def _convert_wt_text(self, match):
        """re.sub 回调：转换单个 <w:t> 标签内的文本。"""
        text = match.group(2)
        # 只在文本包含中文字符时转换，避免无意义的 OpenCC 调用
        if text and any('\u4e00' <= c <= '\u9fff' or '\u3400' <= c <= '\u4dbf' for c in text):
            return match.group(1) + self.convert_text(text) + match.group(3)
        return match.group(0)

    def _convert_wt_texts(self, texts):
        """
        块内全部 <w:t> 文本直接拼接整体转换后按偏移切回：
        一个词常被相邻 run 切开（格式切换、拼写检查、修订边界），
        逐 <w:t> 转换会让词首/词尾的字失去上下文（“乾”“隆”分属两个
        run 时“乾”被单字映射转错）。直接拼接（不插分隔符——分隔符
        会被 OpenCC 分词视为词界）使跨 run 的词保有完整上下文。
        长度一致按原偏移切回；长度变化用前缀转换定位各 <w:t> 边界
        （与 _convert_paragraph_fallback 同方案），词内的字不会被
        错配到相邻 run。
        """
        full = ''.join(texts)
        converted = self.convert_text(full)

        if len(converted) == len(full):
            out = []
            pos = 0
            for t in texts:
                out.append(converted[pos:pos + len(t)])
                pos += len(t)
            return out

        bounds = [0]
        p = 0
        for t in texts:
            p += len(t)
            q = len(self.convert_text(full[:p]))
            bounds.append(min(max(q, bounds[-1]), len(converted)))
        return [converted[bounds[i]:bounds[i + 1]] for i in range(len(texts))]

    def _convert_wt_content(self, content):
        """
        批量转换一段 XML 内容中的全部 <w:t>：拼接整体转换后按各标签
        原偏移切回，标签本身及其属性原样保留。
        """
        matches = list(self._WT_TEXT_RE.finditer(content))
        if not matches:
            return content
        converted = self._convert_wt_texts([m.group(2) for m in matches])
        out = []
        last_end = 0
        for m, c in zip(matches, converted):
            out.append(content[last_end:m.start()])
            out.append(m.group(1) + c + m.group(3))
            last_end = m.end()
        out.append(content[last_end:])
        return ''.join(out)

    def _convert_wt_blocks(self, content):
        """
        按 <w:footnote>/<w:endnote> 块分组转换：一条脚注是一个完整
        文本，块内 <w:t> 批量拼接转换（run 边界不构成词界）；块与块
        之间互不拼接，避免相邻脚注的句尾/句首拼出原文不存在的词。
        块外的游离 <w:t>（不规范文档中罕见）退回逐个转换的旧行为。
        """
        out = []
        last_end = 0
        for m in self._WT_BLOCK_RE.finditer(content):
            out.append(self._WT_TEXT_RE.sub(self._convert_wt_text, content[last_end:m.start()]))
            out.append(m.group(1) + self._convert_wt_content(m.group(2)) + m.group(3))
            last_end = m.end()
        out.append(self._WT_TEXT_RE.sub(self._convert_wt_text, content[last_end:]))
        return ''.join(out)

    def _convert_textboxes_in_xml(self, xml_path) -> bool:
        """
        转换单个 XML 部件中所有文本框（w:txbxContent）内的 <w:t> 文字。

        刻意只处理文本框：正文文字留给 python-docx 阶段按 run 边界
        转换以保留格式。返回该部件是否存在文本框内容。
        """
        try:
            # 检查是否已取消
            if self.is_cancelled_callback and self.is_cancelled_callback():
                return False

            with open(xml_path, 'r', encoding='utf-8') as f:
                content = f.read()

            if '<w:txbxContent' not in content:
                return False

            def convert_txbx(match):
                return (
                    match.group(1)
                    + self._convert_wt_content(match.group(2))
                    + match.group(3)
                )

            converted_content = self._TXBX_RE.sub(convert_txbx, content)

            # 检查是否已取消
            if self.is_cancelled_callback and self.is_cancelled_callback():
                return False

            with open(xml_path, 'w', encoding='utf-8') as f:
                f.write(converted_content)
            return True

        except Exception as e:
            self.log(f"转换文本框内容 {xml_path} 时出错: {e}")
            return False

    def _convert_xml_file(self, xml_path):
        """
        转换XML文件（footnotes.xml / endnotes.xml）中的全部 <w:t> 文本内容。

        采用精准正则匹配 <w:t> 标签内文本的方式，仅替换文字内容，
        不对 XML 做解析-重写操作，从而完全保留原始 XML 结构（命名空间声明、
        属性顺序、XML 声明等），杜绝因 ElementTree 重写导致命名空间前缀
        被篡改（如 w: → ns0:）而使 Word 无法解析脚注/尾注的问题。

        按 <w:footnote>/<w:endnote> 块分组批量转换（见 _convert_wt_blocks）：
        块内 <w:t> 拼接整体转换，跨 run 的词保有完整上下文。
        """
        try:
            # 检查是否已取消
            if self.is_cancelled_callback and self.is_cancelled_callback():
                return

            with open(xml_path, 'r', encoding='utf-8') as f:
                content = f.read()

            # 检查是否已取消
            if self.is_cancelled_callback and self.is_cancelled_callback():
                return

            converted_content = self._convert_wt_blocks(content)

            # 检查是否已取消
            if self.is_cancelled_callback and self.is_cancelled_callback():
                return

            with open(xml_path, 'w', encoding='utf-8') as f:
                f.write(converted_content)

        except Exception as e:
            self.log(f"转换XML文件 {xml_path} 时出错: {e}")

    def convert_document(self, input_path, output_path=None):
        """
        转换整个Word文档，根据设置决定是否保留格式和转换脚注
        """
        # 检查是否已取消
        if self.is_cancelled_callback and self.is_cancelled_callback():
            return None

        if output_path is None:
            filename, ext = os.path.splitext(input_path)
            output_path = f"convert_{filename}{ext}"

        self.log(f"开始转换文档: {input_path}")

        # zip 级预处理：文本框（始终）与脚注/尾注（按设置）
        temp_output = output_path + ".temp.docx"
        pre_success = self._convert_aux_content_via_zip(input_path, temp_output)

        # 检查是否已取消
        if self.is_cancelled_callback and self.is_cancelled_callback():
            if temp_output and os.path.exists(temp_output):
                os.remove(temp_output)
            return None

        if pre_success:
            # 预处理成功，使用temp文件继续处理正文
            processing_file = temp_output
        else:
            # 预处理失败，使用原始文件
            self.log("预处理失败，将只转换正文内容")
            processing_file = input_path
            temp_output = None

        try:
            # 检查是否已取消
            if self.is_cancelled_callback and self.is_cancelled_callback():
                if temp_output and os.path.exists(temp_output):
                    os.remove(temp_output)
                return None

            # 读取文档并转换其他内容
            doc = Document(processing_file)

            # 转换正文段落
            self._convert_paragraphs(doc.paragraphs)

            # 检查是否已取消
            if self.is_cancelled_callback and self.is_cancelled_callback():
                if temp_output and os.path.exists(temp_output):
                    os.remove(temp_output)
                return None

            # 转换表格内容
            self._convert_tables(doc.tables)

            # 检查是否已取消
            if self.is_cancelled_callback and self.is_cancelled_callback():
                if temp_output and os.path.exists(temp_output):
                    os.remove(temp_output)
                return None

            # 只处理已定义的页眉和页脚。访问链接分节的段落会在
            # 没有可继承定义时创建空白部件，也可能重复转换同一部件。
            for section in doc.sections:
                for region in (
                    section.header, section.first_page_header, section.even_page_header,
                    section.footer, section.first_page_footer, section.even_page_footer,
                ):
                    if self.is_cancelled_callback and self.is_cancelled_callback():
                        if temp_output and os.path.exists(temp_output):
                            os.remove(temp_output)
                        return None
                    if not region.is_linked_to_previous:
                        self._convert_paragraphs(region.paragraphs)
                        self._convert_tables(region.tables)

            # 保存最终文档
            doc.save(output_path)
            self.log(f"转换完成，保存至: {output_path}")

            # 清理临时文件
            if temp_output and os.path.exists(temp_output):
                os.remove(temp_output)

            return output_path

        except Exception as e:
            self.log(f"处理文档时出错: {e}")
            if temp_output and os.path.exists(temp_output):
                os.remove(temp_output)
            return None

    def _convert_paragraphs(self, paragraphs):
        """转换段落集合"""
        for paragraph in paragraphs:
            # 检查是否已取消
            if self.is_cancelled_callback and self.is_cancelled_callback():
                return
            self._convert_paragraph(paragraph)

    def _convert_paragraph(self, paragraph):
        """
        转换单个段落，根据设置决定是否保留格式。
        preserve_format=True 时，采用「整段转换 + 按位置切回」策略：
          先拼接段落内所有 run 的文本，作为完整上下文交给 OpenCC 转换；
          再根据字符位置索引将转换结果精准分配回各个 run，从而既保留
          完整的上下文语义，又完全不触碰 run 的格式属性。
        preserve_format=False 时，同样逐 run 处理以保护脚注引用等结构元素，
          将文本集中到第一个有文字的 run 中（丢失 run 级格式）。
        """
        runs = self._paragraph_runs(paragraph)
        if not any((run.text or '').strip() for run in runs):
            return

        if self.preserve_format:
            self._convert_paragraph_with_context(runs)
        else:
            self._convert_paragraph_simple(runs)

    @staticmethod
    def _paragraph_runs(paragraph):
        """
        段落内的全部 run（按文档顺序），包括超链接、修订插入、内容控件、域等
        行内容器里的 run。paragraph.runs 只返回段落的直接子 run，容器里的
        文字会被漏转；paragraph.text = ... 则会把容器连同超链接一起删掉。

        不含两类 run：本段图形里文本框的 run（属于文本框自己的段落，另行
        处理）；拼音指南的注音文字（w:rt，不是正文，也不应混进上下文）。
        """
        p = paragraph._p
        runs = []
        for r in p.iter(qn('w:r')):
            owner = r.getparent()
            in_ruby_text = False
            while owner is not None and owner.tag != qn('w:p'):
                if owner.tag == qn('w:rt'):
                    in_ruby_text = True
                owner = owner.getparent()
            if owner is p and not in_ruby_text:
                runs.append(Run(r, paragraph))
        return runs

    @staticmethod
    def _set_run_text(run, text):
        """
        只改写 run 内的文本类节点。
        run.text = ... 会先清空 run 的全部内容，同一 run 里的图片、分页符、
        脚注引用等非文本节点会被一并删除。
        """
        r = run._r
        # 与 python-docx 计算 run.text 时取的节点一致；分页符/分栏符的文本
        # 为空串，不算文本节点
        nodes = [n for n in r.xpath('w:br | w:cr | w:noBreakHyphen | w:ptab | w:t | w:tab')
                 if str(n)]
        if sum(len(str(n)) for n in nodes) == len(text):
            # 等长：逐个文本节点原位改写，文字与图片等节点的相对位置不变
            pos = 0
            for n in nodes:
                size = len(str(n))
                if n.tag == qn('w:t'):
                    n.text = text[pos:pos + size]
                pos += size
            return
        # 不等长：新文本整体放到第一个文本节点处，再移除旧文本节点
        scratch = OxmlElement('w:r')
        scratch.text = text
        for child in list(scratch):
            nodes[0].addprevious(child)
        for n in nodes:
            r.remove(n)

    def _convert_paragraph_simple(self, runs):
        """
        不保留格式的段落转换。

        与 paragraph.text = ... 不同，此方法在 run 级别操作以保护脚注引用等结构元素：
        - 将段落的完整文本交给 OpenCC 转换（保证上下文语义）
        - 把转换后文本写入第一个有文字内容的 run
        - 清空其余有文字的 run 的文本（不触碰空文本 run）
        - 空文本 run（脚注引用 <w:footnoteReference>、图片 <w:drawing/> 等）
          完全不被修改；有文字的 run 也只改写文本节点，同一 run 里的图片、
          分页符等结构元素得以保留
        - 超链接等行内容器里的文字留在容器内：只在“相邻且同属一个父节点”
          的 run 之间集中文本，不跨容器搬动文字

        效果：run 级格式（粗体、斜体、字号等）丢失，但脚注/尾注引用完好。
        """
        # 检查是否已取消
        if self.is_cancelled_callback and self.is_cancelled_callback():
            return

        # 拼接所有 run 文本
        texts = [run.text or '' for run in runs]
        full_text = ''.join(texts)

        # 如果整个段落没有中文，跳过转换
        if not any('\u4e00' <= c <= '\u9fff' for c in full_text):
            return

        # 整段文本交给 OpenCC 转换（保持上下文语义）
        converted_full = self.convert_text(full_text)

        # 检查是否已取消
        if self.is_cancelled_callback and self.is_cancelled_callback():
            return

        # 如果转换前后文本相同，无需修改任何 run
        if converted_full == full_text:
            return

        bounds = self._run_bounds(texts, full_text, converted_full)

        # 有文字的 run 按“相邻且同属一个父节点”分组：段落直属的 run 被超链接
        # 隔开时前后各成一组，每个超链接（或修订、内容控件等容器）自成一组
        groups = []
        for i, run in enumerate(runs):
            if not texts[i]:
                continue
            if groups and runs[groups[-1][-1]]._r.getparent() is run._r.getparent():
                groups[-1].append(i)
            else:
                groups.append([i])

        for group in groups:
            # 组内文本集中到第一个有实际文字的 run（格式以该 run 为准，其余 run
            # 格式丢失），其余 run 清空文本（run 内的图片、脚注引用等非文本节点保留）
            target = next((i for i in group if texts[i].strip()), group[0])
            self._set_run_text(runs[target],
                               converted_full[bounds[group[0]]:bounds[group[-1] + 1]])
            for i in group:
                if i != target:
                    self._set_run_text(runs[i], '')

    def _convert_paragraph_with_context(self, runs):
        """
        整段转换 + 按位置切回：
        1. 拼接段落内所有 run 文本，得到完整段落文本
        2. 将完整文本交给 OpenCC 转换（拥有完整上下文）
        3. 由于中文繁简转换几乎都是 1:1 字符映射，转换前后长度一致，
           可按字符位置索引将转换结果精准分配回每个 run
        4. 仅改写 run 内的文本节点，不触碰格式属性（rPr）及图片等非文本节点
        """
        # 检查是否已取消
        if self.is_cancelled_callback and self.is_cancelled_callback():
            return

        texts = [run.text or '' for run in runs]
        full_text = ''.join(texts)

        # 如果整个段落没有中文，跳过转换
        if not any('\u4e00' <= c <= '\u9fff' for c in full_text):
            return

        # 1) 整段文本交给 OpenCC 转换（拥有完整上下文）
        converted_full = self.convert_text(full_text)

        # 检查是否已取消
        if self.is_cancelled_callback and self.is_cancelled_callback():
            return

        # 2) 按各 run 的文字在译文中的起止位置切分写回（格式完全不动）
        bounds = self._run_bounds(texts, full_text, converted_full)
        for i, run in enumerate(runs):
            if texts[i]:
                self._set_run_text(run, converted_full[bounds[i]:bounds[i + 1]])

    def _run_bounds(self, texts, full_text, converted_full):
        """
        各 run 的文字在译文中的起止位置：第 i 个 run 对应
        converted_full[bounds[i]:bounds[i + 1]]。

        转换前后等长时就是原文中的位置。

        不等长时（如 s2twp 的“内存”→“記憶體”、自定义转换表的长短映射），
        用“前缀转换”确定每个 run 边界在译文中的落点：对每个 run 的结束
        位置 p，len(convert(full[:p])) 即该边界的译文位置——由 OpenCC 自身
        的分词决定，词内的字不会被错配到相邻 run，每个 run 拿到的正是
        “OpenCC 眼中属于自己的字”，run 级格式与文字的对应关系最忠实
        （旧实现按 difflib 单字符映射，1:多映射会丢中间字符、insert 会
        覆盖前字符映射、delete 会复制出重复字）。

        前缀长度理论上可能非单调（run 边界切在词中间、自定义词典长短
        映射），用钳制保证边界单调递增，最坏退化为按邻近边界对齐——
        不丢字、不重复，仅对应关系略偏。
        """
        ends = []
        for text in texts:
            ends.append((ends[-1] if ends else 0) + len(text))
        if len(converted_full) == len(full_text):
            return [0] + ends

        bounds = [0]
        for end in ends:
            q = len(self.convert_text(full_text[:end]))
            bounds.append(min(max(q, bounds[-1]), len(converted_full)))
        return bounds

    def _convert_tables(self, tables):
        """转换表格内容"""
        for table in tables:
            # 检查是否已取消
            if self.is_cancelled_callback and self.is_cancelled_callback():
                return

            for row in table.rows:
                # 检查是否已取消
                if self.is_cancelled_callback and self.is_cancelled_callback():
                    return

                for cell in row.cells:
                    # 转换单元格中的段落
                    self._convert_paragraphs(cell.paragraphs)

                    # 递归处理嵌套表格
                    for nested_table in cell.tables:
                        self._convert_tables([nested_table])


def convert_docx_file(input_path, output_folder, conversion_type, preserve_format=True, convert_footnotes=True,
                      log_callback=None, is_cancelled_callback=None, keep_original_name=False):
    """
    将Word文档转换为简体/繁体
    :param input_path: 输入文件路径
    :param output_folder: 输出文件夹路径
    :param conversion_type: 转换类型
    :param preserve_format: 是否保留格式
    :param convert_footnotes: 是否转换脚注
    :param log_callback: 日志回调函数
    :param is_cancelled_callback: 取消检查回调函数
    :param keep_original_name: 输出文件名是否与原文件名一致（不加 convert_ 前缀）
    :return: 转换后的文件路径
    """
    def log(msg):
        if log_callback:
            log_callback(msg)

    converter = None
    try:
        # 检查是否已取消
        if is_cancelled_callback and is_cancelled_callback():
            return False

        if not os.path.exists(output_folder):
            os.makedirs(output_folder)
            log(f"创建输出目录: {output_folder}")

        # 检查是否已取消
        if is_cancelled_callback and is_cancelled_callback():
            return False

        if os.path.isfile(input_path) and input_path.lower().endswith('.docx'):
            log(f"正在处理: {os.path.basename(input_path)}")

            # 检查是否已取消
            if is_cancelled_callback and is_cancelled_callback():
                return False

            # 使用新的转换器类
            converter = DocxTraditionalSimplifiedConverter(log_callback, is_cancelled_callback, conversion_type,
                                                            preserve_format, convert_footnotes)
            # 文件名与原文件一致时不加 convert_ 前缀（DOC 转换的临时文件名为 a.doc.docx，输出相应为 a.doc.docx）
            output_name = os.path.basename(input_path) if keep_original_name else f"convert_{os.path.basename(input_path)}"
            output_path = os.path.join(output_folder, output_name)
            result = converter.convert_document(input_path, output_path)

            if result:
                log(f"已保存: {result}")
                return result
            else:
                return False

        else:
            log("错误：输入的路径不是有效的.docx文件")
            return False

    except Exception as e:
        log(f"处理 {input_path} 时出错: {str(e)}")
        return False