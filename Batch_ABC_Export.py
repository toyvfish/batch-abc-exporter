"""=============================================================
 批量ABC导出器 (Batch ABC Exporter)
-------------------------------------------------------------
 插件名称: 批量ABC导出器
 作者: toyvfish
 当前版本: v2.6
 最后更新时间: 2026-12-07
 适用软件: Autodesk Maya (PySide2 / PySide6)
 功能简介: 批量 Alembic (ABC) 导出工具，支持单独/合并导出、
           智能命名模板、自动版本号、同名防覆盖与设置记忆
============================================================="""
# 文件头信息必须保持为模块 docstring(三引号块),勿改回 # 注释:
# 面板标题的版本号优先从 __doc__ 解析,在脚本编辑器粘贴执行等
# 拿不到文件路径的场景下,只有 __doc__ 能随运行的源码被读到
import maya.cmds as cmds
import maya.mel as mel
from maya import OpenMayaUI as omui
import re
import os
import sys
import json
import subprocess
import builtins
import time

# Maya版本兼容性处理
try:
    from PySide6 import QtWidgets, QtCore, QtGui
    from shiboken6 import wrapInstance
    PYSIDE_VERSION = 6
except ImportError:
    try:
        from PySide2 import QtWidgets, QtCore, QtGui
        from shiboken2 import wrapInstance
        PYSIDE_VERSION = 2
    except ImportError:
        raise ImportError("需要PySide2或PySide6支持")

_VERSION_LINE_RE = re.compile(r"^\s*#?\s*当前版本\s*[：:]\s*(\S+)", re.MULTILINE)


def _get_header_candidate_paths():
    """收集文件头信息可能所在的候选路径(docstring 读取失败时的兜底)

    import 导入时 __file__ 即脚本自身路径；在脚本编辑器直接执行文件内容
    等场景 __file__ 可能不存在，此时回退到 Maya 用户脚本目录中的同名脚本
    """
    paths = []
    script_path = globals().get("__file__")
    if script_path:
        paths.append(script_path)
    try:
        user_dir = cmds.internalVar(userScriptDir=True)
        paths.append(os.path.join(user_dir, "Batch_ABC_Export.py"))
    except Exception:
        pass
    return paths


def _read_header_version(default="v2.6"):
    """从文件头信息中读取“当前版本”字段，读取失败时回退 default

    优先解析模块 docstring(__doc__): 无论 import、脚本编辑器粘贴执行
    还是 exec 加载，__doc__ 都随正在运行的源码一起存在，改版本号后
    重新运行立即生效，且不依赖任何文件路径；
    docstring 取不到时再逐个尝试候选路径与编码读取文件头
    """
    doc = globals().get("__doc__")
    if doc:
        match = _VERSION_LINE_RE.search(doc)
        if match:
            return match.group(1)
    for path in _get_header_candidate_paths():
        for encoding in ("utf-8", "mbcs"):   # mbcs: Windows 本地编码兜底
            try:
                with open(path, "r", encoding=encoding) as f:
                    for _ in range(20):   # 只扫描文件开头若干行
                        line = f.readline()
                        if not line:
                            break
                        match = _VERSION_LINE_RE.match(line)
                        if match:
                            return match.group(1)
            except (UnicodeDecodeError, LookupError):
                continue   # 编码不对，换下一种编码重试
            except Exception:
                break   # 文件读不了(不存在/无权限)，换下一个路径
    return default


PLUGIN_NAME = "批量ABC导出器"
PLUGIN_VERSION = _read_header_version()


def get_maya_main_window():
    """获取Maya主窗口指针"""
    maya_ptr = omui.MQtUtil.mainWindow()
    return wrapInstance(int(maya_ptr), QtWidgets.QWidget)

def get_maya_icon(icon_name):
    """获取Maya内置图标"""
    return QtGui.QIcon(":/{0}".format(icon_name))

# 命名规则可用变量: (变量文本, 说明)
AVAILABLE_VARIABLES = [
    ("{name}", "物体名称"),
    ("{scene}", "场景名称"),
    ("{user}", "当前用户"),
    ("{date}", "当前日期"),
    ("{time}", "当前时间"),
    ("{start}", "起始帧"),
    ("{end}", "结束帧"),
    ("##", "自动版本号"),
]

# 预设模板对应的格式文本(索引与下拉框选项一一对应,6 为"自定义")
# apply_template 与格式内容同步共用这一份,避免两处字典不一致
TEMPLATE_PATTERNS = {
    0: "{name}",
    1: "{scene}_{name}_##",
    2: "{scene}_{name}_cache",
    3: "{scene}_{name}_##_{user}",
    4: "{name}_{date}_##",
    5: "{name}_{start}-{end}",
    6: "",  # 自定义
}

# 默认设置存档文件名(存放在 Maya 用户脚本目录,与脚本放哪里无关)
SETTINGS_FILENAME = "abc_exporter_settings.json"

# 出厂默认设置:从未保存过默认、或存档缺失/损坏时使用的基准值
DEFAULT_SETTINGS = {
    "range_mode": "时间滑块",
    "start_frame": 1,
    "end_frame": 120,
    "uv_write": True,
    "uv_sets": False,
    "color_sets": False,
    "world_space": True,
    "visibility": True,
    "face_sets": True,
    "whole_frame": False,
    "creases": False,
    "template_index": 0,
    "name_pattern": "{name}",
    "delete_namespace": True,
    "avoid_overwrite": True,
    "filter_chars": "",
    "trim_count": 0,
    "trim_from_left": False,
    "export_path": "",
}

def _sanitize_settings(state):
    """按出厂默认的键和类型清洗设置 dict

    类型不符的键(如手工编辑存档写错)逐项回退出厂默认,
    其余合法键正常保留,返回一份类型安全的完整设置
    """
    merged = dict(DEFAULT_SETTINGS)
    if not isinstance(state, dict):
        return merged
    for key, default in DEFAULT_SETTINGS.items():
        val = state.get(key, default)
        try:
            if isinstance(default, bool):
                if not isinstance(val, (bool, int)):
                    val = default
                val = bool(val)
            elif isinstance(default, int):
                val = int(val)
            else:
                if not isinstance(val, str):
                    val = default
                val = str(val)
        except (TypeError, ValueError):
            val = default
        merged[key] = val
    return merged

def get_settings_path():
    """默认设置存档的完整路径(Maya 用户脚本目录)"""
    try:
        base = cmds.internalVar(userScriptDir=True)
    except Exception:
        base = os.path.join(os.path.expanduser("~"), "Documents", "maya", "scripts")
    return os.path.join(base, SETTINGS_FILENAME)

def load_saved_settings():
    """读取用户保存的默认设置;文件不存在或损坏时返回空 dict"""
    path = get_settings_path()
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}

def write_settings_file(state):
    """把设置写入存档文件;成功返回 None,失败返回错误信息"""
    try:
        with open(get_settings_path(), "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        return None
    except Exception as e:
        return str(e)

def delete_settings_file():
    """删除存档文件;成功(含文件本就不存在)返回 None,失败返回错误信息"""
    try:
        if os.path.isfile(get_settings_path()):
            os.remove(get_settings_path())
        return None
    except Exception as e:
        return str(e)



class HelpDialog(QtWidgets.QDialog):
    """帮助对话框"""
    def __init__(self, parent=None):
        super(HelpDialog, self).__init__(parent)
        self.setWindowTitle("ABC导出器 帮助")
        self.setModal(True)
        self.setFixedWidth(330)   # 宽度固定为原设定值，不随内容变化
        self.setMinimumHeight(700)
        
        layout = QtWidgets.QVBoxLayout()
        
        # 创建滚动区域
        scroll = QtWidgets.QScrollArea()
        scroll.setWidgetResizable(True)
        
        # 创建标签
        label = QtWidgets.QLabel()
        label.setWordWrap(True)  # 启用自动换行
        label.setAlignment(QtCore.Qt.AlignTop)
        label.setMargin(10)

        # 帮助内容
        help_content = """
<h2>ABC导出器使用方法</h2>

<h3>1. 帧范围设置</h3>
<p><b>范围模式：</b></p>
<p>• <b>当前帧</b>：只导出当前时间轴位置的帧</p>
<p>• <b>时间滑块</b>：导出时间滑块范围内的所有帧</p>
<p>• <b>自定义</b>：手动设置起始和结束帧</p>
<p>• <b>快捷调整</b>：范围模式后方的 - / + 按钮，点击即把起止帧向中间收缩或向两边各扩张 1 帧，并自动切换为自定义模式（当前帧模式下不可用）</p>
<p>------------------------------------------------------------------

<h3>2. 导出选项</h3>
<p>• <b>UV Write</b>：导出UV坐标信息</p>
<p>• <b>Write UV Sets</b>：导出多套UV信息</p>
<p>• <b>Write Color Sets</b>：导出顶点颜色信息</p>
<p>• <b>World Space</b>：以世界坐标导出（推荐）</p>
<p>• <b>Write Visibility</b>：导出可见性动画</p>
<p>• <b>Write Face Sets</b>：导出面组信息</p>
<p>• <b>Whole Frame Geo</b>：每帧导出完整几何体</p>
<p>• <b>Write Creases</b>：导出折痕信息</p>
<p>------------------------------------------------------------------

<h3>3. 命名规则</h3>
<p><b>预设模板：</b></p>
<p>• 物体名称：直接使用物体名</p>
<p>• 角色动画：场景_物体_版本号</p>
<p>• 场景缓存：场景_物体_cache</p>
<p>• 镜头版本：场景_物体_版本_用户</p>
<p>• 日期版本：物体_日期_版本</p>
<p>• 时间范围：物体_起始帧-结束帧</p>
<p>• 自定义格式输入框右侧的 Maya 图标按钮可一键清空格式内容</p>
<p>------------------------------------------------------------------

<p><b>可用变量：</b>（在主界面命名规则区域点击变量按钮，可直接插入到自定义格式输入框）</p>
<p>• {name} - 物体名称</p>
<p>• {scene} - 场景名称</p>
<p>• {user} - 当前用户</p>
<p>• {date} - 当前日期 (YYYYMMDD)</p>
<p>• {time} - 当前时间 (HHMMSS)</p>
<p>• {start} - 起始帧</p>
<p>• {end} - 结束帧</p>
<p>• ## - 自动版本号（v001, v002...）</p>
<p>------------------------------------------------------------------

<h3>4. 高级选项</h3>
<p>• <b>删除命名空间</b>：移除物体名称中的命名空间前缀</p>
<p>• <b>同名自动加后缀防覆盖</b>：导出时若目标文件已存在（如多个同名物体按 {name} 规则单独导出），自动追加 _001、_002 后缀生成新文件，避免相互覆盖（默认开启）</p>
<p>• <b>过滤字符</b>：删除指定字符（用逗号分隔）</p>
<p>• <b>删除末尾</b>：删除名称末尾指定数量的字符</p>
<p>• <b>从左到右</b>：改为从名称开头删除字符</p>
<p>------------------------------------------------------------------

<h3>5. 导出方式</h3>
<p>• <b>单独导出选中</b>：每个选中的物体单独导出为一个ABC文件</p>
<p>• <b>合并导出选中</b>：将所有选中物体合并导出为一个ABC文件</p>
<p>------------------------------------------------------------------
<p>

<h3>6. 使用步骤</h3>
<p>1. 在场景中选择要导出的物体或组</p>
<p>2. 设置帧范围和导出选项</p>
<p>3. 配置命名规则（可选）</p>
<p>4. 选择或输入导出路径</p>
<p>5. 点击导出按钮</p>
<p>------------------------------------------------------------------

<h3>7. 默认设置</h3>
<p>右键点击主界面左下角的 <b>?</b> 按钮（图标右下角带小三角），可弹出默认设置菜单：</p>
<p>• <b>保存当前为默认</b>：把当前全部参数保存为默认，下次启动插件时自动应用</p>
<p>• <b>恢复默认</b>：清除已保存的存档，并把界面还原为出厂默认</p>
<p>• <b>打开设置文件夹</b>：打开存档文件 abc_exporter_settings.json 所在目录（Maya 用户脚本目录）</p>
<p>------------------------------------------------------------------

<h3>8. 注意事项</h3>
<p>• 确保导出路径存在且有写入权限</p>
<p>• 版本号会自动递增，避免覆盖现有文件</p>
<p>• 勾选"同名自动加后缀防覆盖"时，同名物体单独导出不会相互覆盖（自动追加 _001、_002 后缀）</p>
<p>• 可以按ESC键中断导出过程</p>
<p>• 导出过程中会显示进度条和当前处理的物体</p>
"""

        # 更新日志内容
        changelog_content = """
<h2>更新日志</h2>

<h3>v2.6</h3>

<p style="margin-top: 12px">• <b>[新增] AbcExport 插件启用检查</b></p>
<p style="margin-left: 14px">打开插件时自动检测 Maya 内置的 AbcExport 插件，未启用时弹窗询问，确认后自动启用并打开面板，拒绝则不打开。</p>

<p style="margin-top: 12px">• <b>[修复] 再次选择「时间滑块」不刷新起止帧</b></p>
<p style="margin-left: 14px">时间滑块范围改变后，重新选中「时间滑块」即可刷新起止帧，无需再切换到其他模式。</p>

<p style="margin-top: 12px">• <b>[优化] 导出失败提示更醒目</b></p>
<p style="margin-left: 14px">部分物体导出失败时，结果弹窗改为警告样式，标题标明「导出完成（有失败）」并列出失败数量。</p>

<h3>v2.5</h3>

<p style="margin-top: 12px">• <b>[新增] 帧范围快捷收缩 / 扩张按钮</b></p>
<p style="margin-left: 14px">范围模式下拉框后方新增 - / + 按钮：点击 - 把起止帧向中间各收 1 帧，点击 + 向两边各扩 1 帧，并自动切换为自定义模式；「当前帧」模式下按钮置灰不可用。</p>

<p style="margin-top: 12px">• <b>[修复] 修改格式后预设模板未同步</b></p>
<p style="margin-left: 14px">在自定义格式输入框中输入或修改内容后，预设模板下拉框会自动切换为「自定义」，不再停留在原预设名称。</p>

<h3>v2.4</h3>

<p style="margin-top: 12px">• <b>[新增] 自定义格式一键清空</b></p>
<p style="margin-left: 14px">点击即可清空格式内容并同步模板为“自定义”。</p>

<p style="margin-top: 12px">• <b>[移除] 去除窗口最大化按钮</b></p>
<p style="margin-left: 14px">插件独立窗口标题栏只保留最小化与关闭按钮，不再显示最大化按钮。</p>

<p style="margin-top: 12px">• <b>[优化] 进度百分比只显示整数</b></p>
<p style="margin-left: 14px">底部进度条百分比文字去除小数，只显示整数百分比。</p>

<h3>v2.3</h3>

<p style="margin-top: 12px">• <b>[新增] 导出进度改为底部常驻进度条</b></p>
<p style="margin-left: 14px">移除导出进度弹窗，主界面底部新增常驻的状态文本与细进度条，实时显示当前进度与正在处理的物体。</p>

<p style="margin-top: 12px">• <b>[修复] ? 按钮右键菜单关闭后悬浮高亮残留</b></p>
<p style="margin-left: 14px">右键菜单关闭后，? 按钮不再保持悬浮状态的背景高亮。</p>

<p style="margin-top: 12px">• <b>[移除] {assetType} 资产类型与 {shot} 镜头编号变量</b></p>
<p style="margin-left: 14px">两者此前始终输出固定占位值（character / SHOT001），已从可用变量中移除；「场景缓存」「镜头版本」预设模板改用 {scene} 场景名称。</p>

<p style="margin-top: 12px">• <b>[移除] 导出进度窗口</b></p>
<p style="margin-left: 14px">导出进度不再以窗口弹出，集成到插件面板中。</p>

<h3>v2.2</h3>

<p style="margin-top: 12px">• <b>[新增] 默认设置保存与恢复</b></p>
<p style="margin-left: 14px">右键点击主界面左下角的 ? 按钮（图标右下角新增小三角提示），可把当前全部参数保存为默认、恢复出厂默认或打开设置文件夹；下次启动插件时自动应用已保存的默认参数。设置存档位于 Maya 用户脚本目录（abc_exporter_settings.json）。</p>

<p style="margin-top: 12px">• <b>[优化] 可用变量两列排布</b></p>
<p style="margin-left: 14px">命名规则的可用变量列表改为一行两个、两列排布，利用原列表右侧的空白区域，面板更紧凑。</p>

<h3>v2.1</h3>

<p style="margin-top: 12px">• <b>[新增] 可用变量一键插入</b></p>
<p style="margin-left: 14px">命名规则中的可用变量（{name}、{scene}、## 等）由纯文本说明改为可点击按钮，点击即把变量插入自定义格式输入框的光标位置。</p>

<h3>v2.0</h3>

<p style="margin-top: 12px">• <b>[修复] 导出选项不生效</b></p>
<p style="margin-left: 14px">UV Write、Write UV Sets、Write Color Sets、World Space、Write Visibility、Write Face Sets、Whole Frame Geo、Write Creases 现已按勾选状态正确生效。</p>

<p style="margin-top: 12px">• <b>[新增] 同名自动加后缀防覆盖</b>（默认开启）</p>
<p style="margin-left: 14px">导出遇到同名文件时自动追加 _001、_002 等后缀生成新文件；多个同名物体按 {name} 规则导出时不再相互覆盖，单独导出与合并导出均支持。</p>

<p style="margin-top: 12px">• <b>[优化] 帮助窗口选项卡化</b></p>
<p style="margin-left: 14px">帮助窗口改为「更新日志 / 使用帮助」两个可切换选项卡。</p>
"""

        # 更新日志选项卡页
        c_scroll = QtWidgets.QScrollArea()
        c_scroll.setWidgetResizable(True)
        c_label = QtWidgets.QLabel()
        c_label.setWordWrap(True)  # 启用自动换行
        c_label.setAlignment(QtCore.Qt.AlignTop)
        c_label.setMargin(10)
        c_label.setText(changelog_content)
        c_scroll.setWidget(c_label)

        # 选项卡：更新日志 / 使用帮助
        tab_widget = QtWidgets.QTabWidget()
        tab_widget.addTab(c_scroll, "更新日志")
        tab_widget.addTab(scroll, "使用帮助")
        layout.addWidget(tab_widget)

        label.setText(help_content)
        scroll.setWidget(label)
        
        # 关闭按钮
        close_btn = QtWidgets.QPushButton("关闭")
        close_btn.clicked.connect(self.accept)
        layout.addWidget(close_btn)
        
        self.setLayout(layout)

class ABCExporterUI(QtWidgets.QWidget):
    def __init__(self, parent=None):
        super(ABCExporterUI, self).__init__(parent)
        self.setWindowTitle("{0} {1}".format(PLUGIN_NAME, _read_header_version()))
        self.setMinimumWidth(280)
        # 独立窗口:标题栏只保留最小化与关闭按钮,不显示最大化按钮
        self.setWindowFlags(QtCore.Qt.Window
                            | QtCore.Qt.WindowMinimizeButtonHint
                            | QtCore.Qt.WindowCloseButtonHint)
        self.export_path = ""  # 存储导出路径
        self.exporting = False         # 是否正在导出(ESC 中断仅在此时生效)
        self.export_cancelled = False  # ESC 触发的取消标志
        self._export_busy = False       # 避免处理 Qt 事件时重复触发导出
        self.setup_ui()

    def setup_ui(self):
        layout = QtWidgets.QVBoxLayout()
        layout.setContentsMargins(8, 8, 8, 8)  # 外围边距
        layout.setSpacing(8)  # 组件间距
        
        # 帧范围设置 (紧凑布局)
        frame_group = QtWidgets.QGroupBox("帧范围")
        frame_layout = QtWidgets.QGridLayout()
        frame_layout.setVerticalSpacing(6)  # 行间距
        frame_layout.setHorizontalSpacing(10)
        frame_layout.setContentsMargins(8, 12, 8, 12)  # 内边距
        
        # 第一行：范围模式
        frame_layout.addWidget(QtWidgets.QLabel("范围模式:",), 0, 0)
        self.range_mode = QtWidgets.QComboBox()
        self.range_mode.addItems(["当前帧", "时间滑块", "自定义"])
        # 设置默认为时间滑块
        self.range_mode.setCurrentText("时间滑块")
        frame_layout.addWidget(self.range_mode, 0, 1)  # 跨两列

        # 模式下拉框后方成对的 -/+ 按钮:- 向中间收缩帧范围,+ 向两边扩张,
        # 两键之间只留极小间距贴合成一组;压掉主题样式的内边距,
        # 避免两个小按钮被主题默认 padding 撑开,看起来相隔很远
        shift_layout = QtWidgets.QHBoxLayout()
        shift_layout.setSpacing(2)
        shift_qss = "QPushButton { padding: 0px; margin: 0px; }"
        self.frame_minus_btn = QtWidgets.QPushButton("-")
        self.frame_minus_btn.setFixedSize(20, 20)
        self.frame_minus_btn.setStyleSheet(shift_qss)
        self.frame_minus_btn.setToolTip("帧范围向中间各收缩 1 帧")
        self.frame_plus_btn = QtWidgets.QPushButton("+")
        self.frame_plus_btn.setFixedSize(20, 20)
        self.frame_plus_btn.setStyleSheet(shift_qss)
        self.frame_plus_btn.setToolTip("帧范围向两边各扩张 1 帧")
        shift_layout.addWidget(self.frame_minus_btn)
        shift_layout.addWidget(self.frame_plus_btn)
        # AlignLeft 让布局按内容收紧:该列宽度由下方的结束帧输入框撑开,
        # 若不指定对齐,多余宽度会被 QBoxLayout 平均塞进两键间隙,
        # 导致 - 和 + 看起来相隔很远
        frame_layout.addLayout(shift_layout, 0, 2, QtCore.Qt.AlignLeft)

        # 第二行：帧数输入
        frame_layout.addWidget(QtWidgets.QLabel("起始/结束"), 1, 0)
        self.start_frame = QtWidgets.QSpinBox()
        self.start_frame.setRange(-100000, 100000)
        self.start_frame.setFixedWidth(70)  # 宽度
        self.start_frame.setValue(int(cmds.playbackOptions(q=True, min=True)))
        frame_layout.addWidget(self.start_frame, 1, 1)
        self.end_frame = QtWidgets.QSpinBox()
        self.end_frame.setRange(-100000, 100000)
        self.end_frame.setFixedWidth(70)
        self.end_frame.setValue(int(cmds.playbackOptions(q=True, max=True)))
        frame_layout.addWidget(self.end_frame, 1, 2)
        
        # 根据默认模式设置帧输入框状态
        self.start_frame.setEnabled(False)
        self.end_frame.setEnabled(False)
        # 默认时间滑块模式,加减按钮可用;切到当前帧模式时
        # 由 update_frame_range 统一置灰
        self.frame_minus_btn.setEnabled(True)
        self.frame_plus_btn.setEnabled(True)

        # 连接信号
        # currentIndexChanged 仅在切换到不同选项时触发；补连 activated
        # (用户每次选中都触发，含重复选当前项)，保证场景时间滑块范围
        # 改变后再次选中“时间滑块”也能重新读取播放范围刷新起止帧
        self.range_mode.currentIndexChanged.connect(self.update_frame_range)
        self.range_mode.activated.connect(self.update_frame_range)
        self.frame_minus_btn.clicked.connect(lambda: self.shift_frame_range(-1))
        self.frame_plus_btn.clicked.connect(lambda: self.shift_frame_range(1))
                
        frame_group.setLayout(frame_layout)

        # 导出选项
        options_group = QtWidgets.QGroupBox("导出选项")
        options_layout = QtWidgets.QGridLayout()
        self.uv_write = QtWidgets.QCheckBox("UV Write")
        self.uv_sets = QtWidgets.QCheckBox("Write UV Sets")
        self.color_sets = QtWidgets.QCheckBox("Write Color Sets")
        self.world_space = QtWidgets.QCheckBox("World Space") 
        self.visibility = QtWidgets.QCheckBox("Write Visibility")
        self.face_sets = QtWidgets.QCheckBox("Write Face Sets")
        self.whole_frame = QtWidgets.QCheckBox("Whole Frame Geo")
        self.creases = QtWidgets.QCheckBox("Write Creases")

        # 设置默认勾选状态
        self.uv_write.setChecked(True)
        self.world_space.setChecked(True)
        self.visibility.setChecked(True)
        self.face_sets.setChecked(True)
                
        options_layout.addWidget(self.uv_write, 0, 0)
        options_layout.addWidget(self.uv_sets, 0, 1)
        options_layout.addWidget(self.color_sets, 1, 0)
        options_layout.addWidget(self.world_space, 1, 1)
        options_layout.addWidget(self.visibility, 2, 0) 
        options_layout.addWidget(self.face_sets, 2, 1)
        options_layout.addWidget(self.whole_frame, 3, 0)
        options_layout.addWidget(self.creases, 3, 1)
        options_group.setLayout(options_layout)

        # 命名规则组 - 将高级选项整合到现有布局中
        name_group = QtWidgets.QGroupBox("命名规则")
        main_layout = QtWidgets.QVBoxLayout()  # 垂直布局

        # 预设模板
        templates_layout = QtWidgets.QHBoxLayout()
        templates_layout.addWidget(QtWidgets.QLabel("预设模板:"))
        main_layout.addLayout(templates_layout)

        # 预设模板选项
        template_layout = QtWidgets.QHBoxLayout()
        self.template_combo = QtWidgets.QComboBox()
        self.template_combo.addItems([
            "物体名称: {name}", 
            "角色动画: {scene}_{name}_##",
            "场景缓存: {scene}_{name}_cache",
            "镜头版本: {scene}_{name}_##_{user}",
            "日期版本: {name}_{date}_##",
            "时间范围: {name}_{start}-{end}",
            "自定义"
        ])
        template_layout.addWidget(self.template_combo)
        self.template_combo.setCurrentIndex(0)  # 默认选中物体名称模板
        self.template_combo.currentIndexChanged.connect(self.apply_template)
        main_layout.addLayout(template_layout)

        # 自定义格式
        pattern_layout = QtWidgets.QHBoxLayout()
        pattern_layout.addWidget(QtWidgets.QLabel("自定义格式:"))
        main_layout.addLayout(pattern_layout)

        # 输入名称 + 清空按钮:按钮紧贴输入框右侧,输入框让出按钮宽度,
        # 整行宽度保持不变,避免为此增加插件窗口宽度
        name_layout = QtWidgets.QHBoxLayout()
        name_layout.setSpacing(2)   # 输入框与清空图标贴得更近
        self.name_pattern = QtWidgets.QLineEdit("{name}")
        name_layout.addWidget(self.name_pattern, 1)   # 占据按钮以外的剩余宽度
        self.clear_pattern_btn = QtWidgets.QPushButton()
        # 矢量绘制"×"清空图标:Maya 内置 Delete / deleteSmall 等资源
        # 在部分版本 QIcon 非空但渲染为空白(资源注册了但内容缺失),
        # 不可靠;自绘按设备像素比以物理像素抗锯齿光栅化,任意缩放
        # 比例与深浅主题下都清晰,不依赖 Maya 资源
        clear_icon = self.make_vector_close_icon()
        if clear_icon.isNull():
            self.clear_pattern_btn.setText("×")
        else:
            self.clear_pattern_btn.setIcon(clear_icon)
        self.clear_pattern_btn.setIconSize(QtCore.QSize(16, 16))
        self.clear_pattern_btn.setFixedSize(20, 20)   # 只占行内宽度,不撑宽窗口
        self.clear_pattern_btn.setFlat(True)
        self.clear_pattern_btn.setToolTip("清空自定义格式输入框")
        self.clear_pattern_btn.setStyleSheet("""
            QPushButton {
                border: none;
                background: transparent;
                padding: 0;
            }
            QPushButton:hover {
                background-color: rgba(255, 255, 255, 30);
                border-radius: 4px;
            }
            QPushButton:pressed {
                background-color: rgba(255, 255, 255, 50);
            }
        """)
        self.clear_pattern_btn.clicked.connect(self.clear_name_pattern)
        # 格式内容被手动改动(输入/粘贴/插入变量)后若不再匹配所选预设,
        # 自动把预设模板下拉框同步切换为"自定义"
        self.name_pattern.textChanged.connect(self.sync_template_to_custom)
        name_layout.addWidget(self.clear_pattern_btn)
        main_layout.addLayout(name_layout)
        
        # 变量提示:每个变量改为可点击按钮,点击即插入到自定义格式输入框
        main_layout.addWidget(QtWidgets.QLabel("可用变量 (点击插入):"))
        var_list = QtWidgets.QGridLayout()   # 两列网格,一行排两个变量
        var_list.setContentsMargins(0, 0, 0, 0)
        var_list.setHorizontalSpacing(10)   # 左右两组变量之间的间隔
        var_list.setVerticalSpacing(3)   # 按钮行间距,避免按钮连在一起
        for index, (var, desc) in enumerate(AVAILABLE_VARIABLES):
            var_btn = QtWidgets.QPushButton(var)
            var_btn.setFixedHeight(13)   # 紧凑按钮高度
            var_btn.setToolTip("点击将 {0} 插入到自定义格式输入框({1})".format(var, desc))
            # 边框与文字颜色跟随界面文字颜色,避免纯白过亮刺眼
            text_color = self.palette().color(QtGui.QPalette.WindowText)
            text_css = text_color.name()
            hover_css = "rgba({0}, {1}, {2}, 40)".format(
                text_color.red(), text_color.green(), text_color.blue())
            var_btn.setStyleSheet(
                "QPushButton {"
                "    background: transparent;"   # 透明背景
                "    border: 1px solid " + text_css + ";"   # 边框接近界面文字颜色
                "    color: " + text_css + ";"   # 文字接近界面文字颜色
                "    border-radius: 3px;"
                "    padding: 0 3px;"
                "}"
                "QPushButton:hover {"
                "    background: " + hover_css + ";"   # 悬停轻微反馈
                "}"
            )
            var_btn.clicked.connect(lambda checked=False, v=var: self.insert_variable(v))
            cell = QtWidgets.QHBoxLayout()   # 按钮与说明成组,组内间距保持原样
            cell.setContentsMargins(0, 0, 0, 0)
            cell.setSpacing(3)    # 说明文字与按钮之间保留少量间距
            cell.addWidget(var_btn)
            desc_label = QtWidgets.QLabel("- " + desc)
            cell.addWidget(desc_label)
            cell.addStretch()   # 内容靠左,右侧留白
            var_list.addLayout(cell, index // 2, index % 2)
        var_list.setColumnStretch(0, 1)   # 左右两列均分剩余宽度
        var_list.setColumnStretch(1, 1)
        main_layout.addLayout(var_list)

        # +++ 水平分割线 +++
        h_line = QtWidgets.QFrame()
        h_line.setFrameShape(QtWidgets.QFrame.HLine)
        h_line.setFrameShadow(QtWidgets.QFrame.Sunken)
        main_layout.addWidget(h_line)

        # 选项行：删除命名空间 + 同名自动加后缀防覆盖（同一行并排）
        checkbox_row = QtWidgets.QHBoxLayout()
        self.namespace_cb = QtWidgets.QCheckBox("删除命名空间")
        self.namespace_cb.setChecked(True) # 默认勾选状态
        checkbox_row.addWidget(self.namespace_cb)

        # 同名文件防覆盖选项
        self.avoid_overwrite_cb = QtWidgets.QCheckBox("同名自动加后缀防覆盖")
        self.avoid_overwrite_cb.setToolTip(
            "导出时若目标文件已存在（例如多个同名物体按 {name} 规则导出），\n"
            "自动追加 _001、_002 等后缀生成新文件，避免相互覆盖")
        self.avoid_overwrite_cb.setChecked(True) # 默认勾选状态
        checkbox_row.addWidget(self.avoid_overwrite_cb)
        checkbox_row.addStretch()  # 弹性空间，选项靠左排列

        main_layout.addLayout(checkbox_row)

        # 过滤设置
        filter_layout = QtWidgets.QHBoxLayout()
        filter_layout.addWidget(QtWidgets.QLabel("过滤字符:"))
        self.filter_input = QtWidgets.QLineEdit()
        self.filter_input.setPlaceholderText("_,geo,mesh")
        self.filter_input.setMaximumWidth(180)
        filter_layout.addWidget(self.filter_input)
        main_layout.addLayout(filter_layout)
        
        # 截断设置
        trim_layout = QtWidgets.QHBoxLayout()
        trim_layout.addWidget(QtWidgets.QLabel("删除末尾:"))
        self.trim_spin = QtWidgets.QSpinBox()
        self.trim_spin.setMaximumWidth(80)
        trim_layout.addWidget(self.trim_spin)
        trim_layout.addWidget(QtWidgets.QLabel("个字符"))
        trim_layout.addStretch()  # 弹性空间
        main_layout.addLayout(trim_layout)
        # 向选择复选框
        self.trim_direction_cb = QtWidgets.QCheckBox("从左到右")
        self.trim_direction_cb.setToolTip("勾选后从名称开头删除字符")
        trim_layout.addWidget(self.trim_direction_cb)

        name_group.setLayout(main_layout)
        
        # 导出路径设置组
        path_group = QtWidgets.QGroupBox("导出路径")
        path_layout = QtWidgets.QVBoxLayout()
        path_layout.setContentsMargins(8, 12, 8, 12)
        
        # 路径输入和选择
        path_input_layout = QtWidgets.QHBoxLayout()
        self.path_input = QtWidgets.QLineEdit()
        self.path_input.setPlaceholderText("输入或选择导出路径...")
        # 允许手动输入
        self.path_input.textChanged.connect(self.on_path_changed)
        path_input_layout.addWidget(self.path_input)
        
        self.browse_btn = QtWidgets.QPushButton()
        self.browse_btn.setIcon(get_maya_icon("fileOpen.png"))
        self.browse_btn.setIconSize(QtCore.QSize(23, 23))  # 图标大小为24x24
        self.browse_btn.clicked.connect(self.browse_export_path)
        self.browse_btn.setFixedSize(25, 25)
        self.browse_btn.setFlat(True)  # 设置为扁平样式，无边框
        self.browse_btn.setStyleSheet("""
            QPushButton {
                border: none;
                background: transparent;
            }
            QPushButton:hover {
                background-color: rgba(255, 255, 255, 30);
                border-radius: 6px;
            }
            QPushButton:pressed {
                background-color: rgba(255, 255, 255, 50);
            }
        """)
        path_input_layout.addWidget(self.browse_btn)

        path_layout.addLayout(path_input_layout)
        path_group.setLayout(path_layout)

        # 导出按钮区域
        button_layout = QtWidgets.QHBoxLayout()
        
        # 帮助按钮:左键显示帮助,右键弹出默认设置菜单
        # 图标右下角合成小三角,提示该按钮带有右键菜单(仿 Maya 工具栏样式)
        help_btn = QtWidgets.QPushButton()
        help_btn.setIcon(self.make_menu_indicator_icon("help.png"))
        help_btn.setIconSize(QtCore.QSize(26, 26))
        help_btn.clicked.connect(self.show_help)
        help_btn.setFixedSize(30, 30)
        help_btn.setFlat(True)
        help_btn.setToolTip("左键:帮助与更新日志 / 右键:默认设置")
        help_btn.setStyleSheet("""
            QPushButton {
                border: none;
                background: transparent;
            }
            QPushButton:hover {
                background-color: rgba(255, 255, 255, 30);
                border-radius: 6px;
            }
            QPushButton:pressed {
                background-color: rgba(255, 255, 255, 50);
            }
        """)
        help_btn.setContextMenuPolicy(QtCore.Qt.CustomContextMenu)
        help_btn.customContextMenuRequested.connect(
            lambda pos, btn=help_btn: self.show_defaults_menu(btn))
        button_layout.addWidget(help_btn)
        
        # 导出按钮
        export_btn = QtWidgets.QPushButton("单独导出选中")
        export_btn.clicked.connect(self.do_export)
        export_btn.setStyleSheet("""
            QPushButton {
                background-color: #4CAF50;
                color: white;
                border: none;
                padding: 6px 16px;
                border-radius: 4px;
                font-weight: bold;
            }
            QPushButton:hover {
                background-color: #45a049;
            }
            QPushButton:pressed {
                background-color: #3d8b40;
            }
        """)
        button_layout.addWidget(export_btn)
        
        # 合并导出按钮
        merge_export_btn = QtWidgets.QPushButton("合并导出选中")
        merge_export_btn.clicked.connect(self.do_merge_export)
        merge_export_btn.setStyleSheet("""
            QPushButton {
                background-color: #2196F3;
                color: white;
                border: none;
                padding: 6px 16px;
                border-radius: 4px;
                font-weight: bold;
            }
            QPushButton:hover {
                background-color: #1976D2;
            }
            QPushButton:pressed {
                background-color: #1565C0;
            }
        """)
        button_layout.addWidget(merge_export_btn)
        
        layout.addWidget(frame_group)
        layout.addWidget(options_group)
        layout.addWidget(name_group)
        layout.addWidget(path_group)
        # 进度区:常驻的文本标签 + 细进度条(导出时实时刷新,取代原弹窗)
        self.progress_label = QtWidgets.QLabel("就绪")
        layout.addWidget(self.progress_label)
        self.progress_bar = QtWidgets.QProgressBar()
        self.progress_bar.setRange(0, 1000)
        self.progress_bar.setValue(0)
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setFixedHeight(4)
        self.progress_bar.setStyleSheet("""
            QProgressBar {
                background-color: #646464;
                border: none;
                border-radius: 2px;
            }
            QProgressBar::chunk {
                background-color: #56abdf;
                border-radius: 2px;
            }
        """)
        layout.addWidget(self.progress_bar)

        layout.addLayout(button_layout)
        self.setLayout(layout)

        # 启动时应用用户保存的默认设置;
        # 无存档、存档损坏或字段类型异常时,统一回退为出厂默认
        try:
            self.apply_settings(load_saved_settings())
        except Exception:
            pass

    def show_help(self):
        """显示帮助对话框"""
        help_dialog = HelpDialog(self)
        help_dialog.exec_()

    def make_vector_close_icon(self, size=14):
        """矢量绘制"×"清空图标,任意 DPI 下都清晰锐利

        直接用 QPainter 抗锯齿绘制 X 形:按 devicePixelRatio 以物理像素
        光栅化,全程不做位图缩放;线宽与端点边距按逻辑尺寸自适应,
        颜色跟随主题文字色,深浅主题都清晰。不依赖 Maya 图标资源,
        任何 Maya 版本下显示一致
        """
        try:
            try:
                dpr = float(self.devicePixelRatioF())
            except Exception:
                dpr = 1.0
            if dpr <= 0:
                dpr = 1.0
            size = max(1, int(size))
            phys = max(1, int(round(size * dpr)))   # 物理像素画布尺寸

            image = QtGui.QImage(phys, phys,
                                 QtGui.QImage.Format_ARGB32_Premultiplied)
            image.setDevicePixelRatio(dpr)   # 标记后统一用逻辑坐标绘制
            image.fill(QtCore.Qt.transparent)

            painter = QtGui.QPainter(image)
            painter.setRenderHint(QtGui.QPainter.Antialiasing, True)
            color = self.palette().color(QtGui.QPalette.WindowText)
            if not color.isValid():
                color = QtGui.QColor(255, 255, 255)
            line_w = max(1.0, float(round(size / 8.0)))   # 逻辑线宽,随图标缩放
            pen = QtGui.QPen(color, line_w)
            pen.setCapStyle(QtCore.Qt.RoundCap)
            painter.setPen(pen)
            inset = line_w / 2.0 + 1.0   # 端点留边,避免圆头被画布裁掉
            painter.drawLine(QtCore.QLineF(inset, inset,
                                           size - inset, size - inset))
            painter.drawLine(QtCore.QLineF(size - inset, inset,
                                           inset, size - inset))
            painter.end()

            pixmap = QtGui.QPixmap.fromImage(image)
            try:
                pixmap.setDevicePixelRatio(dpr)
            except Exception:
                pass
            return QtGui.QIcon(pixmap)
        except Exception:
            # 极端情况(如旧版 Qt 缺少 DPR 接口)回退为空图标,上层用文字兜底
            return QtGui.QIcon()

    def make_menu_indicator_icon(self, icon_name):
        """给图标右下角合成一个小三角,提示按钮带有右键菜单(仿 Maya 工具栏样式)

        画布 26px 略小于按钮:原图标仍居中绘制(位置与无三角时一致),
        小三角贴画布右下角,与图标图形保持一小段间隔、贴近按钮角落
        """
        glyph_size = 20
        canvas = 26
        base = get_maya_icon(icon_name).pixmap(glyph_size, glyph_size)
        pix = QtGui.QPixmap(canvas, canvas)
        pix.fill(QtCore.Qt.transparent)
        painter = QtGui.QPainter(pix)
        offset = (canvas - glyph_size) // 2   # 图标在画布中居中
        painter.drawPixmap(offset, offset, base)
        # 三角颜色跟随界面文字色,深浅主题下都可见
        text_color = self.palette().color(QtGui.QPalette.WindowText)
        painter.setRenderHint(QtGui.QPainter.Antialiasing, True)
        painter.setPen(QtCore.Qt.NoPen)
        painter.setBrush(text_color)
        leg = 10
        # 顶点外扩 1px 并让画布裁剪,保证三角填满画布最右下角的像素
        painter.drawPolygon(QtGui.QPolygonF([
            QtCore.QPointF(canvas - leg, canvas + 1),
            QtCore.QPointF(canvas + 1, canvas + 1),
            QtCore.QPointF(canvas + 1, canvas - leg),
        ]))
        painter.end()
        return QtGui.QIcon(pix)

    def make_themed_icon(self, icon_name, size=18):
        """取 Maya 内置图标,裁掉透明边后放大居中,并按主题文字色着色

        Maya 内置图标画布通常大于图形本身且带透明边距,直接使用会显得
        又小又偏。这里先取非透明内容的包围盒,把图形缩放居中到目标画布,
        再把颜色替换为当前主题文字色,深色/浅色主题下都清晰可见
        """
        try:
            icon = get_maya_icon(icon_name)
            if icon.isNull():
                return QtGui.QIcon()
            # 取内置图标可用的最大尺寸作为源图,避免先缩小再放大导致模糊
            sizes = icon.availableSizes()
            if sizes:
                source_size = max(sizes, key=lambda s: s.width() * s.height())
            else:
                source_size = QtCore.QSize(size * 4, size * 4)
            base = icon.pixmap(source_size)
            if base.isNull():
                return QtGui.QIcon()
            image = base.toImage().convertToFormat(QtGui.QImage.Format_ARGB32)

            # 1. 查找非透明内容的包围盒,裁掉 Maya 图标自带的透明边距
            left, top = image.width(), image.height()
            right = bottom = -1
            for y in range(image.height()):
                for x in range(image.width()):
                    if image.pixelColor(x, y).alpha() > 0:
                        left = min(left, x)
                        top = min(top, y)
                        right = max(right, x)
                        bottom = max(bottom, y)
            if right < left or bottom < top:
                return QtGui.QIcon()

            # 2. 按设备像素比缩放到正方形画布,并居中(四周留 1 逻辑像素)
            try:
                dpr = float(base.devicePixelRatio())
            except Exception:
                dpr = 1.0
            if dpr <= 0:
                dpr = 1.0
            canvas = max(1, int(round(size * dpr)))
            margin = max(1, int(round(dpr)))
            avail = max(1, canvas - margin * 2)
            cropped = image.copy(left, top, right - left + 1, bottom - top + 1)
            scaled = cropped.scaled(avail, avail,
                                    QtCore.Qt.KeepAspectRatio,
                                    QtCore.Qt.SmoothTransformation)
            canvas_image = QtGui.QImage(canvas, canvas,
                                        QtGui.QImage.Format_ARGB32)
            canvas_image.fill(QtCore.Qt.transparent)
            painter = QtGui.QPainter(canvas_image)
            painter.setRenderHint(QtGui.QPainter.SmoothPixmapTransform, True)
            painter.drawImage((canvas - scaled.width()) // 2,
                              (canvas - scaled.height()) // 2, scaled)
            painter.end()

            # 3. 按主题文字色着色(保留 alpha,确保深浅主题都清晰)
            text_color = self.palette().color(QtGui.QPalette.WindowText)
            for y in range(canvas_image.height()):
                for x in range(canvas_image.width()):
                    alpha = canvas_image.pixelColor(x, y).alpha()
                    if alpha:
                        canvas_image.setPixelColor(x, y, QtGui.QColor(
                            text_color.red(), text_color.green(),
                            text_color.blue(), alpha))

            pixmap = QtGui.QPixmap.fromImage(canvas_image)
            try:
                pixmap.setDevicePixelRatio(dpr)
            except Exception:
                pass
            return QtGui.QIcon(pixmap)
        except Exception:
            # 极端情况(如旧版 Qt 不支持逐像素 API)回退,交给上层用备用图标/文字
            return QtGui.QIcon()

    def set_progress(self, current, total, text):
        """按实际已处理工作量更新进度,百分比文字只显示整数,不显示小数"""
        value = max(0, min(1000, int(current / total * 1000))) if total > 0 else 0
        self.progress_bar.setValue(value)
        percent = int(value / 10)   # 0~100 整数百分比:直接截断小数位
        self.progress_label.setText(f"{percent}%  {text}")
        QtWidgets.QApplication.processEvents()

    def run_export(self, job, file_name, start, end, completed, total, text):
        """利用 Alembic 逐帧回调反馈进度，不拆分原有导出作业。"""
        callback_name = "_batch_abc_export_progress_{:x}".format(id(self))
        frame_count = max(1, end - start + 1)
        frame_done = 0
        last_update = 0.0

        def on_frame():
            nonlocal frame_done, last_update
            if self.exporting and self.export_cancelled:
                return
            frame_done = min(frame_done + 1, frame_count)
            value = min(999, int((completed + frame_done / frame_count) * 1000 / total))
            if value <= self.progress_bar.value():
                return
            now = time.monotonic()
            if now - last_update < 0.1:
                return
            last_update = now
            self.set_progress(value, 1000, text)

        setattr(builtins, callback_name, on_frame)
        try:
            callback = "__import__('builtins').{}()".format(callback_name)
            job += f' -pythonPerFrameCallback \\"{callback}\\"'
            job += f' -file \\"{file_name}\\" "'
            mel.eval(job)
        finally:
            delattr(builtins, callback_name)

    def keyPressEvent(self, event):
        """导出过程中按 ESC 中断(取代原弹窗的取消按钮)"""
        if event.key() == QtCore.Qt.Key_Escape and self.exporting:
            self.export_cancelled = True
            self.progress_label.setText("正在取消,等待当前物体完成...")
            event.accept()
            return
        super(ABCExporterUI, self).keyPressEvent(event)

    def closeEvent(self, event):
        if self._export_busy:
            event.ignore()
            if self.exporting:
                self.export_cancelled = True
                self.progress_label.setText("正在取消,等待当前物体完成...")
            return
        super(ABCExporterUI, self).closeEvent(event)

    def show_defaults_menu(self, btn):
        """弹出默认设置右键菜单"""
        menu = QtWidgets.QMenu(self)
        menu.addAction("保存当前为默认", self.save_as_default)
        menu.addAction("恢复默认", self.restore_defaults)
        menu.addSeparator()
        menu.addAction("打开设置文件夹", self.open_settings_folder)
        menu.exec_(btn.mapToGlobal(QtCore.QPoint(0, btn.height())))
        # 菜单以模态事件循环弹出:右键的释放事件会被菜单吞掉,按钮的
        # "按下"标志卡住;关闭后按钮也收不到 Leave 事件,"悬浮"标志卡住,
        # 两者都会让样式表的 :hover / :pressed 高亮残留。
        # 菜单关闭后清除按下标志,并按鼠标真实位置决定是否清除悬浮标志,
        # 鼠标确实还在按钮上时(如 ESC 关闭菜单)保留正常悬浮反馈
        btn.setDown(False)
        if not btn.rect().contains(btn.mapFromGlobal(QtGui.QCursor.pos())):
            btn.setAttribute(QtCore.Qt.WA_UnderMouse, False)
        btn.update()

    def save_as_default(self):
        """把当前全部参数写入存档,作为下次启动的默认设置"""
        error = write_settings_file(self.collect_settings())
        if error:
            QtWidgets.QMessageBox.warning(self, "保存默认", "保存默认设置失败:\n{0}".format(error))
            return
        QtWidgets.QMessageBox.information(self, "保存默认",
            "已将当前参数保存为默认设置,下次启动插件时自动应用。")

    def restore_defaults(self):
        """确认后清除存档,并把界面还原为出厂默认"""
        ret = QtWidgets.QMessageBox.question(
            self, "恢复默认",
            "将清除已保存的默认设置存档,并把所有参数还原为出厂默认。\n确定继续?",
            QtWidgets.QMessageBox.Yes | QtWidgets.QMessageBox.No,
            QtWidgets.QMessageBox.No)
        if ret != QtWidgets.QMessageBox.Yes:
            return
        error = delete_settings_file()
        if error:
            QtWidgets.QMessageBox.warning(self, "恢复默认", "删除设置存档失败:\n{0}".format(error))
            return
        self.apply_settings(DEFAULT_SETTINGS)
        QtWidgets.QMessageBox.information(self, "恢复默认", "已恢复为出厂默认设置。")

    def open_settings_folder(self):
        """在系统文件管理器中打开设置存档所在目录"""
        folder = os.path.dirname(get_settings_path())
        try:
            if hasattr(os, "startfile"):        # Windows
                os.startfile(folder)
            elif sys.platform == "darwin":      # macOS
                subprocess.Popen(["open", folder])
            else:                               # Linux
                subprocess.Popen(["xdg-open", folder])
        except Exception as e:
            QtWidgets.QMessageBox.warning(self, "打开设置文件夹", "无法打开文件夹:\n{0}".format(e))

    def collect_settings(self):
        """收集当前界面全部参数,组成可序列化的 dict"""
        return {
            "range_mode": self.range_mode.currentText(),
            "start_frame": self.start_frame.value(),
            "end_frame": self.end_frame.value(),
            "uv_write": self.uv_write.isChecked(),
            "uv_sets": self.uv_sets.isChecked(),
            "color_sets": self.color_sets.isChecked(),
            "world_space": self.world_space.isChecked(),
            "visibility": self.visibility.isChecked(),
            "face_sets": self.face_sets.isChecked(),
            "whole_frame": self.whole_frame.isChecked(),
            "creases": self.creases.isChecked(),
            "template_index": self.template_combo.currentIndex(),
            "name_pattern": self.name_pattern.text(),
            "delete_namespace": self.namespace_cb.isChecked(),
            "avoid_overwrite": self.avoid_overwrite_cb.isChecked(),
            "filter_chars": self.filter_input.text(),
            "trim_count": self.trim_spin.value(),
            "trim_from_left": self.trim_direction_cb.isChecked(),
            "export_path": self.export_path,
        }

    def apply_settings(self, state):
        """把设置 dict 应用到界面;缺失的键用出厂默认值补齐

        起止帧仅在自定义模式下还原:其余模式的帧范围始终跟随当前场景,
        避免界面显示与实际导出范围不符的旧数值。
        """
        merged = _sanitize_settings(state)

        # 范围模式:setCurrentText 会触发 update_frame_range,
        # 非自定义模式下起止帧会按当前场景重新计算,这正是需要的行为
        mode = str(merged["range_mode"])
        if mode in ("当前帧", "时间滑块", "自定义"):
            self.range_mode.setCurrentText(mode)
        if self.range_mode.currentText() == "自定义":
            self.start_frame.setValue(int(merged["start_frame"]))
            self.end_frame.setValue(int(merged["end_frame"]))

        checkboxes = (
            ("uv_write", self.uv_write),
            ("uv_sets", self.uv_sets),
            ("color_sets", self.color_sets),
            ("world_space", self.world_space),
            ("visibility", self.visibility),
            ("face_sets", self.face_sets),
            ("whole_frame", self.whole_frame),
            ("creases", self.creases),
            ("delete_namespace", self.namespace_cb),
            ("avoid_overwrite", self.avoid_overwrite_cb),
            ("trim_from_left", self.trim_direction_cb),
        )
        for key, checkbox in checkboxes:
            checkbox.setChecked(bool(merged[key]))

        # 先设模板(会触发 apply_template 改写格式),再设格式文本,
        # 顺序保证最终以存档中的格式文本为准
        template_index = int(merged["template_index"])
        if 0 <= template_index < self.template_combo.count():
            self.template_combo.setCurrentIndex(template_index)
        self.name_pattern.setText(str(merged["name_pattern"]))

        self.filter_input.setText(str(merged["filter_chars"]))
        self.trim_spin.setValue(int(merged["trim_count"]))

        # setText 会触发 on_path_changed,自动完成路径格式统一并更新 export_path
        self.path_input.setText(str(merged["export_path"]))

    def on_path_changed(self):
        """当路径输入框内容改变时更新export_path并统一格式"""
        raw_path = self.path_input.text().strip()
        if raw_path:
            # 统一路径格式：反斜杠转正斜杠
            formatted_path = raw_path.replace("\\", "/")
            # 确保路径末尾有斜杠
            if not formatted_path.endswith("/"):
                formatted_path += "/"
            self.export_path = formatted_path
            
            # 如果格式化后的路径与输入不同，更新显示（避免无限循环）
            if formatted_path != raw_path:
                # 暂时断开信号连接，避免递归调用
                self.path_input.textChanged.disconnect()
                self.path_input.setText(formatted_path)
                # 重新连接信号
                self.path_input.textChanged.connect(self.on_path_changed)
        else:
            self.export_path = ""

    def browse_export_path(self):
        """浏览并选择导出路径"""
        options = QtWidgets.QFileDialog.Options()
        folder_path = QtWidgets.QFileDialog.getExistingDirectory(self, "选择 ABC 导出文件夹", "", options=options)
        if folder_path:
            self.current_folder_path = folder_path
            self.path_input.setText(folder_path)

    def process_object_name(self, raw_name):
        """执行高级命名规则处理"""
        processed = raw_name
        
        # 1. 删除命名空间
        if self.namespace_cb.isChecked():
            processed = processed.split(":")[-1]
        
        # 2. 去除指定字符
        filter_chars = self.filter_input.text().strip()
        if filter_chars:
            for char in filter_chars.split(','):
                if char:  # 避免空字符串
                    processed = processed.replace(char.strip(), '')
        
        # 3. 末尾截断
        trim_count = self.trim_spin.value()
        if trim_count > 0:
            if self.trim_direction_cb.isChecked():  # 方向判断
                # 从左到右截断（保留右侧字符）
                processed = processed[trim_count:] if len(processed) > trim_count else ""
            else:
                # 原有从右到左截断
                processed = processed[:-trim_count] if len(processed) > trim_count else processed
        
        return self.sanitize_name(processed)

    def apply_template(self):
        self.name_pattern.setText(TEMPLATE_PATTERNS.get(self.template_combo.currentIndex(), ""))
    
    def insert_variable(self, var):
        """把变量插入到自定义格式输入框的当前光标位置

        光标前已有内容时,先自动补一个下划线分隔,避免变量直接粘连;
        若光标前一个字符已是下划线,则不再重复添加
        """
        line_edit = self.name_pattern
        pos = line_edit.cursorPosition()
        text = line_edit.text()
        prefix = ""
        if pos > 0 and text[:pos]:
            prefix = "" if text[pos - 1] == "_" else "_"
        line_edit.setText(text[:pos] + prefix + var + text[pos:])
        line_edit.setCursorPosition(pos + len(prefix) + len(var))
        line_edit.setFocus()

    def sync_template_to_custom(self):
        """格式内容与所选预设不一致时,把预设模板下拉框同步切到“自定义”

        手动输入、粘贴或插入变量都会使格式偏离预设,下拉框若仍停留在
        旧预设名称,会误以为格式还是该预设;内容与预设模板一致时不切换,
        避免选中预设填充内容时被误判为自定义
        """
        index = self.template_combo.currentIndex()
        if index == 6:   # 6 = 自定义,无需同步
            return
        if self.name_pattern.text() != TEMPLATE_PATTERNS.get(index, ""):
            # 只切下拉框、不触发 apply_template,避免再次改写输入框内容
            self.template_combo.blockSignals(True)
            self.template_combo.setCurrentIndex(6)
            self.template_combo.blockSignals(False)

    def clear_name_pattern(self):
        """一键清空自定义格式输入框(预设模板经 textChanged 自动同步为“自定义”)"""
        self.name_pattern.clear()
        self.name_pattern.setFocus()

    def shift_frame_range(self, delta):
        """扩张 / 收缩帧范围,起止帧各向外或向内移动 delta 帧

        delta>0 向两边扩张(1001-1010 → 1000-1011),
        delta<0 向中间收缩(1001-1010 → 1002-1009);
        时间滑块 / 当前帧模式下导出始终读取场景范围,只改数值不会生效;
        点击按钮即视为手动微调,范围模式自动切换为自定义
        """
        if self.range_mode.currentText() != "自定义":
            self.range_mode.setCurrentText("自定义")
        self.start_frame.setValue(self.start_frame.value() - delta)
        self.end_frame.setValue(self.end_frame.value() + delta)

    def update_frame_range(self):
        """根据范围模式更新帧范围控件状态"""
        mode = self.range_mode.currentText()
        # 当前帧模式下起止帧恒等于当前帧,加减无意义,按钮置灰
        self.frame_minus_btn.setEnabled(mode != "当前帧")
        self.frame_plus_btn.setEnabled(mode != "当前帧")
        if mode == "自定义":
            self.start_frame.setEnabled(True)
            self.end_frame.setEnabled(True)
        else:
            self.start_frame.setEnabled(False)
            self.end_frame.setEnabled(False)
            
            if mode == "当前帧":
                current = int(cmds.currentTime(q=True))
                self.start_frame.setValue(current)
                self.end_frame.setValue(current)
            elif mode == "时间滑块":
                self.start_frame.setValue(int(cmds.playbackOptions(q=True, min=True)))
                self.end_frame.setValue(int(cmds.playbackOptions(q=True, max=True)))
                
    def sanitize_name(self, name):
        """清理非法文件名字符"""
        return re.sub(r'[\\/:*?"<>|]', '_', name)

    def build_export_options(self):
        """根据界面勾选状态构建 AbcExport 作业字符串选项

        注意：AbcExport 的这些导出开关都是布尔旗标（无参数），
        必须单独书写，不能附带参数值。
        诸如 "-uvWrite 1" 的写法属于非法语法——多出来的 "1" 会被
        AbcExport 当成未知参数警告忽略（或直接报错），导致勾选无效。
        """
        export_options = []
        if self.uv_write.isChecked():
            export_options.append("-uvWrite")
        if self.uv_sets.isChecked():
            export_options.append("-writeUVSets")
        if self.color_sets.isChecked():
            export_options.append("-writeColorSets")
        if self.world_space.isChecked():
            export_options.append("-worldSpace")
        if self.visibility.isChecked():
            export_options.append("-writeVisibility")
        if self.face_sets.isChecked():
            export_options.append("-writeFaceSets")
        if self.whole_frame.isChecked():
            export_options.append("-wholeFrameGeo")
        if self.creases.isChecked():
            export_options.append("-writeCreases")
        return export_options

    def resolve_duplicate_name(self, file_path, final_name):
        """同名文件防覆盖：目标文件已存在时追加 _001 式后缀，返回不重复的文件名

        返回 None 表示 001~999 后缀均被占用，无法生成不重复的文件名
        """
        if not os.path.exists(f"{file_path}{final_name}.abc"):
            return final_name
        for suffix in range(1, 1000):
            test_name = f"{final_name}_{suffix:03d}"
            if not os.path.exists(f"{file_path}{test_name}.abc"):
                return test_name
        return None

    def do_merge_export(self):
        """合并导出选中物体为一个ABC文件"""
        from datetime import datetime

        if self._export_busy:
            return

        # 检查是否已选择导出路径
        if not self.export_path:
            QtWidgets.QMessageBox.warning(self, "警告", "请先选择或输入导出路径！")
            return
        
        # 验证路径是否存在
        test_path = self.export_path.rstrip("/")
        if not os.path.exists(test_path):
            QtWidgets.QMessageBox.warning(self, "警告", f"路径不存在：{test_path}")
            return
        
        selected = cmds.ls(sl=True, long=True) or []
        if not selected:
            cmds.warning("请先选择要导出的物体或组")
            return

        
        # 获取基础变量
        scene_path = cmds.file(q=True, sceneName=True) or "untitled"
        scene_name = os.path.splitext(os.path.basename(scene_path))[0]
        current_user = os.getenv('USERNAME') or os.getenv('USER') or "unknown"
        current_date = datetime.now().strftime("%Y%m%d")
        current_time = datetime.now().strftime("%H%M%S")
        
        # 获取帧范围
        mode = self.range_mode.currentText()
        if mode == "当前帧":
            start = end = int(cmds.currentTime(q=True))
        elif mode == "时间滑块":
            start = int(cmds.playbackOptions(q=True, min=True))
            end = int(cmds.playbackOptions(q=True, max=True))
        else:  # 自定义模式
            start = self.start_frame.value()
            end = self.end_frame.value()

        # 构建导出选项参数（布尔旗标，不带参数值）
        export_options = self.build_export_options()

        # 确保导出路径格式正确
        file_path = self.export_path.replace("\\", "/")
        if not file_path.endswith("/"):
            file_path += "/"

        self._export_busy = True
        try:
            # 显示处理阶段
            self.set_progress(0, 1, "处理文件名...")
            
            # 使用最后一个选中物体的名称作为文件名
            last_obj = selected[-1]
            raw_name = last_obj.split('|')[-1]
            obj_name = self.process_object_name(raw_name)
            
            # 准备所有可能的变量
            variables = {
                'name': obj_name,
                'scene': scene_name,
                'user': current_user,
                'date': current_date,
                'time': current_time,
                'start': start,
                'end': end,
            }
            
            # 格式化文件名
            try:
                base_name = self.name_pattern.text().format(**variables)
            except KeyError as e:
                cmds.warning(f"模板变量错误: {e}")
                base_name = obj_name  # 回退到物体名称
            
            # 显示版本检查阶段
            self.set_progress(0, 1, "检查版本号...")
            
            # 处理版本号
            if "##" in base_name:
                version = 1
                while True:
                    version_str = f"v{version:03d}"  # 三位数版本号
                    test_name = base_name.replace("##", version_str)
                    full_path = f"{file_path}{test_name}.abc"
                    if not os.path.exists(full_path):
                        break
                    version += 1
                    if version > 999:
                        cmds.warning(f"版本号超过最大值 (v999): {obj_name}")
                        version_str = f"v{version:03d}"
                        break
                final_name = base_name.replace("##", version_str)
            else:
                final_name = base_name

            # 同名文件防覆盖
            if self.avoid_overwrite_cb.isChecked():
                dedup_name = self.resolve_duplicate_name(file_path, final_name)
                if dedup_name is None:
                    QtWidgets.QMessageBox.warning(self, "导出中止",
                        f"无法为 {final_name} 生成不重复的文件名（后缀已达上限），已取消导出")
                    return
                if dedup_name != final_name:
                    print(f"目标文件已存在，自动添加后缀 -> {dedup_name}")
                    final_name = dedup_name

            # 构建完整文件路径
            file_name = f"{file_path}{final_name}.abc"

            # 显示导出阶段
            obj_names = [obj.split('|')[-1] for obj in selected]
            progress_text = f"正在合并导出 {len(selected)} 个物体: {', '.join(obj_names[:3])}{'...' if len(obj_names) > 3 else ''}"
            self.set_progress(0, 1, progress_text)

            # 构建完整导出命令 - 合并导出所有选中物体
            cmd = f'AbcExport -j "-frameRange {start} {end}'
            # 添加所有选中的物体
            for obj in selected:
                cmd += f' -root {obj}'
            if export_options:
                cmd += " " + " ".join(export_options)
            # 执行导出，进度由 AbcExport 已导出帧驱动
            self.run_export(cmd, file_name, start, end, 0, 1, progress_text)
            print(f"成功合并导出: {file_name}")
            
            # 显示完成阶段
            self.set_progress(1, 1, "导出完成")
            
            
            # 显示成功消息
            QtWidgets.QMessageBox.information(self, "导出结果", f"合并导出完成！\n文件: {final_name}.abc\n包含 {len(selected)} 个物体")
            
        except Exception as e:
            self.progress_label.setText("合并导出失败,详见脚本编辑器错误日志")
            cmds.warning(f"合并导出失败: {str(e)}")
            import traceback
            traceback.print_exc()
            QtWidgets.QMessageBox.critical(self, "导出错误", f"合并导出失败:\n{str(e)}")
        finally:
            self._export_busy = False

    def do_export(self):
        """单独导出选中物体为一个ABC文件"""
        from datetime import datetime

        if self._export_busy:
            return

        # 检查是否已选择导出路径
        if not self.export_path:
            QtWidgets.QMessageBox.warning(self, "警告", "请先选择或输入导出路径！")
            return
        
        # 验证路径是否存在
        test_path = self.export_path.rstrip("/")  # 移除末尾斜杠进行检查
        if not os.path.exists(test_path):
            QtWidgets.QMessageBox.warning(self, "警告", f"路径不存在：{test_path}")
            return
        
        selected = cmds.ls(sl=True, long=True) or []
        if not selected:
            cmds.warning("请先选择要导出的物体或组")
            return
    
        
        # 获取基础变量
        scene_path = cmds.file(q=True, sceneName=True) or "untitled"
        scene_name = os.path.splitext(os.path.basename(scene_path))[0]
        current_user = os.getenv('USERNAME') or os.getenv('USER') or "unknown"
        current_date = datetime.now().strftime("%Y%m%d")
        current_time = datetime.now().strftime("%H%M%S")
        
        # 获取帧范围
        mode = self.range_mode.currentText()
        if mode == "当前帧":
            start = end = int(cmds.currentTime(q=True))
        elif mode == "时间滑块":
            start = int(cmds.playbackOptions(q=True, min=True))
            end = int(cmds.playbackOptions(q=True, max=True))
        else:  # 自定义模式
            start = self.start_frame.value()
            end = self.end_frame.value()
    
        # 构建导出选项参数（布尔旗标，不带参数值）
        export_options = self.build_export_options()
    
        # 确保导出路径格式正确
        file_path = self.export_path.replace("\\", "/")
        if not file_path.endswith("/"):
            file_path += "/"
    
        # 批量导出
        # 进入导出流程,允许按 ESC 中断
        self._export_busy = True
        self.exporting = True
        self.export_cancelled = False
        success_count = 0
        processed_count = 0
        total_count = len(selected)
        self.set_progress(0, total_count, "准备单独导出...")

        for i, obj in enumerate(selected):
            # 检查是否被取消(导出中按 ESC,物体之间响应)
            if self.export_cancelled:
                break
            progress_text = f"正在导出: {obj.split('|')[-1]} ({i + 1}/{total_count})"
            self.set_progress(i, total_count, progress_text)
            if self.export_cancelled:
                break

            try:
                # 生成合法文件名
                raw_name = obj.split('|')[-1]
                obj_name = self.process_object_name(raw_name)
                
                # 准备所有可能的变量
                variables = {
                    'name': obj_name,
                    'scene': scene_name,
                    'user': current_user,
                    'date': current_date,
                    'time': current_time,
                    'start': start,
                    'end': end,
                }
                
                # 格式化文件名
                try:
                    base_name = self.name_pattern.text().format(**variables)
                except KeyError as e:
                    cmds.warning(f"模板变量错误: {e}")
                    base_name = obj_name  # 回退到物体名称
                
                # 处理版本号
                if "##" in base_name:
                    version = 1
                    while True:
                        version_str = f"v{version:03d}"  # 修改02d为03d实现三位数
                        test_name = base_name.replace("##", version_str)
                        full_path = f"{file_path}{test_name}.abc"  # 直接拼接，不使用os.path.join
                        if not os.path.exists(full_path):
                            break
                        version += 1
                        if version > 999:  # 修改上限为999
                            cmds.warning(f"版本号超过最大值 (v999): {obj_name}")  # 更新提示信息
                            version_str = f"v{version:03d}"
                            break
                    final_name = base_name.replace("##", version_str)
                else:
                    final_name = base_name
    
                # 同名文件防覆盖
                if self.avoid_overwrite_cb.isChecked():
                    dedup_name = self.resolve_duplicate_name(file_path, final_name)
                    if dedup_name is None:
                        cmds.warning(f"跳过 {obj}: 无法为 {final_name} 生成不重复的文件名（后缀已达上限）")
                        continue
                    if dedup_name != final_name:
                        print(f"{obj}: 目标文件已存在，自动添加后缀 -> {dedup_name}")
                        final_name = dedup_name

                # 构建完整文件路径
                file_name = f"{file_path}{final_name}.abc"
    
                # 构建完整导出命令
                cmd = f'AbcExport -j "-frameRange {start} {end}'
                cmd += f' -root {obj}'
                if export_options:
                    cmd += " " + " ".join(export_options)
                # 单个文件仍由一个 AbcExport 作业完成，逐帧回调只反馈进度
                self.run_export(cmd, file_name, start, end, i, total_count, progress_text)
                print(f"成功导出: {file_name}")
                success_count += 1
                
            except Exception as e:
                cmds.warning(f"导出失败 {obj}: {str(e)}")
                import traceback
                traceback.print_exc()
            finally:
                processed_count = i + 1
                self.set_progress(processed_count, total_count,
                                  f"已处理 {processed_count}/{total_count} 个物体")

        self.exporting = False

        # 显示汇总结果
        failed_count = processed_count - success_count
        if self.export_cancelled and processed_count < total_count:
            msg = f"导出已取消！已完成 {success_count}/{total_count} 个物体"
        else:
            msg = f"导出完成！成功 {success_count}/{total_count} 个物体"

        if failed_count > 0:
            # 有失败时换警告弹窗与醒目文案，避免与全部成功的提示过于相似被忽略
            msg += f"，失败 {failed_count} 个！"
            box_title = "导出完成（有失败）"
            box_text = (f"{msg}\n"
                        f"失败原因请查看脚本编辑器错误日志。")
            box_func = QtWidgets.QMessageBox.warning
        else:
            box_title = "导出结果"
            box_text = msg
            box_func = QtWidgets.QMessageBox.information

        # 百分比表示已处理工作量；失败数量由汇总文本单独说明
        self.set_progress(processed_count, total_count, msg)
        self._export_busy = False

        box_func(self, box_title, box_text)


def ensure_abc_export_plugin():
    """确保 Maya 内置 AbcExport 插件已加载，未加载时询问并自动启用

    面板的导出功能依赖 AbcExport 命令，未启用时面板不直接打开：
    - 已加载(或本次加载成功)返回 True，放行打开面板；
    - 用户拒绝启用、或加载失败返回 False，不打开面板
    """
    try:
        if cmds.pluginInfo("AbcExport", query=True, loaded=True):
            return True
    except Exception:
        pass   # 查询异常(如命令不可用)按未加载处理，走询问流程

    try:
        parent = get_maya_main_window()
    except Exception:
        parent = None
    reply = QtWidgets.QMessageBox.question(
        parent,
        "AbcExport 插件未启用",
        "批量ABC导出器依赖 Maya 内置的 AbcExport 插件，当前未启用。\n"
        "是否立即启用？",
        QtWidgets.QMessageBox.Yes | QtWidgets.QMessageBox.No,
        QtWidgets.QMessageBox.Yes)
    if reply != QtWidgets.QMessageBox.Yes:
        return False

    try:
        cmds.loadPlugin("AbcExport")
        return True
    except Exception as e:
        QtWidgets.QMessageBox.warning(
            parent, "启用失败",
            "AbcExport 插件启用失败：\n{0}\n\n"
            "可在 Windows → 设置/插件管理器(Plug-in Manager) 中手动启用后重试。"
            .format(e))
        return False


def show():
    global ui
    # 面板依赖 AbcExport 插件，未启用时先询问是否自动启用，拒绝则不打开面板
    if not ensure_abc_export_plugin():
        return None
    try:
        ui.close()
    except:
        pass
    
    # 获取Maya主窗口作为父级
    maya_main = get_maya_main_window()
    ui = ABCExporterUI(parent=maya_main)
    
    # 设置窗口属性
    ui.setAttribute(QtCore.Qt.WA_DeleteOnClose)
    ui.show()
    return ui

# 创建停靠面板版本
def create_dockable():
    control_name = "abcExporterDock"
    if cmds.workspaceControl(control_name, exists=True):
        cmds.deleteUI(control_name)
    
    control = cmds.workspaceControl(
        control_name,
        label="ABC导出器 {0}".format(_read_header_version()),
        tabToControl=["AttributeEditor", -1],
        initialWidth=400
    )
    
    # 将Qt控件嵌入Maya面板
    ptr = omui.MQtUtil.findControl(control)
    widget = wrapInstance(int(ptr), QtWidgets.QWidget)
    widget.setLayout(QtWidgets.QVBoxLayout())
    exporter_ui = show()
    if exporter_ui is None:
        # AbcExport 未启用且用户拒绝/启用失败，show 已提示，清理空面板
        cmds.deleteUI(control)
        return None
    widget.layout().addWidget(exporter_ui)

# 使用浮动版本
show()