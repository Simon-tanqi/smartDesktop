"""文件操作工具：扫描、移动、复制、解析文件夹"""
import os
import re
import json
import shutil
import uuid
import datetime

from . import register_tool, path_params

# 前导零数字串 / 超长数字串视为 ID（如手机号、订单号），不做数值化
_ID_LIKE_RE = re.compile(r"^0\d+$")
_LONG_DIGIT_RE = re.compile(r"^\d{12,}$")


def _read_csv_with_fallback(path: str, **kwargs):
    """按常见中文办公编码依次尝试读取 CSV（UTF-8 BOM → GB18030 → GBK → Latin-1）。"""
    import pandas as pd

    last_err = None
    for enc in ("utf-8-sig", "gb18030", "gbk", "latin-1"):
        try:
            return pd.read_csv(path, encoding=enc, **kwargs)
        except (UnicodeDecodeError, UnicodeError) as e:
            last_err = e
            continue
    raise last_err if last_err else UnicodeError("无法识别 CSV 编码")


def _coerce_object_column(series):
    """把文本型数字（千分位/货币符号）转成数值；保留前导零、超长数字等 ID 列。"""
    import pandas as pd

    # pandas 3.x 的字符串列 dtype 为 str，不再是 object，两者都要处理
    if not (pd.api.types.is_object_dtype(series) or pd.api.types.is_string_dtype(series)):
        return series
    raw = series.dropna()
    if raw.empty:
        return series
    text = raw.astype(str).str.strip()
    # ID 类列（00123 / 13800000000 这类）保持文本，避免丢前导零或精度
    if text.map(lambda v: bool(_ID_LIKE_RE.match(v) or _LONG_DIGIT_RE.match(v))).any():
        return series
    cleaned = (text.str.replace(",", "", regex=False)
                   .str.replace("，", "", regex=False)
                   .str.replace("¥", "", regex=False)
                   .str.replace("￥", "", regex=False)
                   .str.replace("$", "", regex=False)
                   .str.replace(" ", "", regex=False))
    nums = pd.to_numeric(cleaned, errors="coerce")
    if nums.notna().mean() < 0.9:
        return series
    out = series.astype(object).copy()
    out.loc[nums.index] = nums
    return out


def _looks_numeric(value) -> bool:
    """判断单元格值是否像数值（兼容千分位与货币符号），用于表头行打分。"""
    import pandas as pd

    if value is None or (isinstance(value, float) and pd.isna(value)):
        return False
    if isinstance(value, bool):
        return False
    if isinstance(value, (int, float)):
        return True
    s = str(value).strip().replace(",", "").replace("¥", "").replace("￥", "").replace("$", "").replace(" ", "")
    if not s:
        return False
    try:
        float(s)
        return True
    except ValueError:
        return False


def _detect_header_row(file_path: str, sheet_name=None, max_scan: int = 10) -> int:
    """自动探测表头所在行（0 基）。

    真实报表常见结构：第 1 行合并标题、第 2 行制表说明、第 3 行才是表头。
    打分依据：该行非空单元格比例、列名唯一性、字符串占比，以及下一行的数值占比。
    只有当某行明显优于首行时才覆盖，避免把普通表误判。
    """
    import pandas as pd

    is_csv = str(file_path).lower().endswith(".csv")
    try:
        if is_csv:
            raw = _read_csv_with_fallback(file_path, header=None, nrows=max_scan,
                                          dtype=str, keep_default_na=False)
        else:
            # sheet_name=None 会让 pandas 返回 dict（全部 sheet），这里只探测第一张表
            raw = pd.read_excel(file_path, sheet_name=0 if sheet_name is None else sheet_name,
                                header=None, nrows=max_scan)
    except Exception:
        return 0
    if raw.empty or raw.shape[0] < 2:
        return 0

    ncols = raw.shape[1]
    scores = []
    for i in range(min(len(raw) - 1, max_scan)):
        vals = [v for v in raw.iloc[i].tolist() if pd.notna(v) and str(v).strip() != ""]
        if not vals:
            scores.append(-1.0)
            continue
        uniq = len({str(v) for v in vals})
        str_ratio = sum(isinstance(v, str) for v in vals) / len(vals)
        nxt = [v for v in raw.iloc[i + 1].tolist() if pd.notna(v) and str(v).strip() != ""]
        num_ratio = sum(_looks_numeric(v) for v in nxt) / len(nxt) if nxt else 0.0
        score = (len(vals) / max(ncols, 1)) * 2 + (uniq / len(vals)) + str_ratio + num_ratio
        scores.append(score)

    best_i = max(range(len(scores)), key=lambda k: scores[k])
    if best_i != 0 and scores[best_i] - scores[0] >= 0.8 and scores[best_i] >= 3.2:
        return best_i
    return 0


def _read_table(file_path: str, sheet_name=None, header_row=None, nrows=None):
    """统一读取表格：CSV 编码回退 + 表头定位 + 文本数字规范化。

    header_row 为 None 时自动探测表头行，适配“标题行 + 表头行”的真实报表。
    """
    import pandas as pd

    if header_row is None:
        header_row = _detect_header_row(file_path, sheet_name)

    is_csv = str(file_path).lower().endswith(".csv")
    if is_csv:
        df = _read_csv_with_fallback(file_path, header=header_row, nrows=nrows,
                                     dtype=str, keep_default_na=False)
        df = df.replace({"": None})
    else:
        df = pd.read_excel(file_path, sheet_name=0 if sheet_name is None else sheet_name,
                           header=header_row, nrows=nrows)

    if isinstance(df, dict):  # 多 sheet
        df = df[list(df.keys())[0]]

    df.columns = [str(c).strip().lstrip("\ufeff") for c in df.columns]
    for col in df.columns:
        df[col] = _coerce_object_column(df[col])
    return df


def _count_total_rows(file_path: str, sheet_name=None):
    """统计文件真实总行数（含表头）；失败返回 None。"""
    try:
        if str(file_path).lower().endswith(".csv"):
            with open(file_path, "rb") as f:
                return sum(1 for _ in f)
        import openpyxl
        wb = openpyxl.load_workbook(file_path, read_only=True)
        ws = wb[sheet_name] if sheet_name and sheet_name in wb.sheetnames else wb.active
        total = ws.max_row
        wb.close()
        return total
    except Exception:
        return None


def _create_excel_copy(source_path: str) -> str:
    """复制Excel源文件到副本，返回副本文件路径。

    副本命名规则: {原文件名}_copy_{年月日_时分秒_微秒}_{4位随机}.xlsx
    使用微秒 + 随机后缀，避免同一秒内多次操作命中同一副本路径导致结果互相覆盖。
    副本与源文件在同一目录下。如果源文件不存在，返回 None。
    """
    if not os.path.exists(source_path):
        return None

    dir_name = os.path.dirname(source_path)
    base_name = os.path.basename(source_path)
    name_without_ext, ext = os.path.splitext(base_name)

    for _ in range(10):
        timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        copy_path = os.path.join(dir_name, f"{name_without_ext}_copy_{timestamp}_{uuid.uuid4().hex[:4]}{ext}")
        if not os.path.exists(copy_path):
            shutil.copy2(source_path, copy_path)
            return copy_path
    # 极端情况下回退到 UUID 全名
    copy_path = os.path.join(dir_name, f"{name_without_ext}_copy_{uuid.uuid4().hex}{ext}")
    shutil.copy2(source_path, copy_path)
    return copy_path


@register_tool(timeout=30)
@path_params("path")  # 确保路径参数被标记，便于安全审计
def scan_directory(path: str, max_results: int = 200):
    """
    扫描指定路径下的第一层文件和文件夹，返回 JSON 对象。
    
    Args:
        path: 要扫描的目录绝对路径（读操作不限制 workspace，任意位置可扫描）
        max_results: 最大返回条目数，默认 200，防止上下文溢出
    """
    # 1. 路径安全校验（读操作放开 workspace：允许任意位置读取）
    from .code_tools import _resolve_path_read
    target_path = _resolve_path_read(path)
    if not target_path:
        return json.dumps({
            "success": False,
            "message": f"非法路径或路径不在 workspace 范围内: {path}"
        }, ensure_ascii=False)

    try:
        entries = []
        total_count = 0
        truncated = False
        
        with os.scandir(target_path) as iterator:
            for entry in iterator:
                total_count += 1
                if len(entries) < max_results:
                    entries.append(entry.name)
                else:
                    truncated = True
                    break  # 达到上限后停止遍历，节省性能
        
        # 2. 统一返回格式（必须有 success 键）
        return json.dumps({
            "success": True,
            "data": entries,
            "total": total_count,
            "truncated": truncated,
            "message": f"扫描成功，共 {total_count} 项，返回 {len(entries)} 项" + ("（已截断）" if truncated else "")
        }, ensure_ascii=False)
        
    except PermissionError:
        return json.dumps({
            "success": False,
            "message": f"权限不足，无法访问目录: {target_path}"
        }, ensure_ascii=False)
    except FileNotFoundError:
        return json.dumps({
            "success": False,
            "message": f"目录不存在: {target_path}"
        }, ensure_ascii=False)
    except Exception as e:
        return json.dumps({
            "success": False,
            "message": f"扫描失败: {str(e)}"
        }, ensure_ascii=False)

@register_tool(timeout=30)
def resolve_folder(parent_dir: str, target_name: str):
    """在 parent_dir 下查找所有子文件夹，返回候选列表及匹配提示。"""
    if not os.path.isdir(parent_dir):
        return json.dumps({"success": False, "message": f"父目录不存在: {parent_dir}"})
    try:
        folders = [d for d in os.listdir(parent_dir) if os.path.isdir(os.path.join(parent_dir, d))]
        return json.dumps({"parent": parent_dir, "target_name": target_name, "folders": folders}, ensure_ascii=False)
    except Exception as e:
        return json.dumps({"success": False, "message": str(e)})


# ==================== 文件复制工具 ====================

@register_tool(timeout=30)
def copy_file_to_workspace(source_path: str, dest_filename: str = None):
    """将外部文件复制到工作区（workspace）。source_path: 源文件绝对路径, dest_filename: 目标文件名（可选，默认使用源文件名）"""
    from .code_tools import _ensure_workspace
    from core.safety_policy import match_sensitive_copy_root
    
    # 敏感系统路径硬拦截（工具层 Path B）：C:\Windows、C:\Program Files、
    # C:\Program Files (x86)、C:\ProgramData 不允许复制（复制语义四目录保护），
    # 命中直接拒绝（系统级文案），禁止通过"复制副本再读"绕过读取保护。
    # 注：读取语义已放宽（仅 C:\Windows），但复制仍保持四目录限制。
    _sensitive_hit = match_sensitive_copy_root(source_path)
    if _sensitive_hit:
        return json.dumps({
            "success": False,
            "message": "内容不允许操作，如需操作请用户自行手动操作",
            "details": {
                "路径": _sensitive_hit,
                "操作": "复制",
                "说明": "C 盘稳定系统文件夹（Windows / Program Files / ProgramData）下的文件不允许任何操作",
            },
        }, ensure_ascii=False)
    
    try:
        if not os.path.exists(source_path):
            return json.dumps({"success": False, "message": f"源文件不存在: {source_path}"}, ensure_ascii=False)
        
        workspace_root = _ensure_workspace()
        
        if not dest_filename:
            dest_filename = os.path.basename(source_path)
        
        dest_path = os.path.join(workspace_root, dest_filename)
        
        if os.path.exists(dest_path):
            source_stat = os.stat(source_path)
            dest_stat = os.stat(dest_path)
            
            if source_stat.st_size == dest_stat.st_size and source_stat.st_mtime <= dest_stat.st_mtime:
                return json.dumps({
                    "success": True,
                    "message": f"工作区已存在相同文件，跳过复制",
                    "source_path": source_path,
                    "dest_path": dest_path,
                    "copied": False
                }, ensure_ascii=False)
        
        shutil.copy2(source_path, dest_path)
        
        return json.dumps({
            "success": True,
            "message": f"文件已复制到工作区",
            "source_path": source_path,
            "dest_path": dest_path,
            "copied": True
        }, ensure_ascii=False)
        
    except Exception as e:
        return json.dumps({"success": False, "message": f"复制失败: {str(e)}"}, ensure_ascii=False)


# ═══════════════════════════════════════════════════════════════
#  预留接口：工作区副本修改后覆写原始路径（未来方案，未实现）
# ═══════════════════════════════════════════════════════════════
def apply_workspace_edit(source_path: str, dest_filename: str = None) -> str:
    """【预留接口 · 未实现】承载未来"原始路径 → 复制到工作区 → 修改副本 → 用户确认 → 覆写原始路径"流程。

    TODO（未来实现）：
      1. 校验副本与原始路径归属：原始路径须在允许操作范围内，副本须位于 workspace 内；
      2. 依据确认开关 confirm_override（config.confirm_override）决定跳过人工确认或弹出确认；
      3. 用户确认后，将工作区副本内容原子覆写回原始路径。

    当前仅占位：不注册为工具（无 @register_tool）、不接入任何工具调用链，
    调用直接抛出 NotImplementedError，禁止在现有流程中引用。
    """
    raise NotImplementedError("apply_workspace_edit 为预留接口，尚未实现，禁止接入工具调用链。")


# ==================== Excel 高级处理工具 ====================

@register_tool(timeout=60)
def excel_pivot(file_path: str, index_cols: list, value_cols: list, agg_func: str = "sum", sheet_name: str = "透视表"):
    """创建Excel透视表。file_path: Excel文件路径, index_cols: 行索引列名列表, value_cols: 数值列名列表, agg_func: 聚合函数(sum/mean/count), sheet_name: 输出工作表名"""
    import pandas as pd

    try:
        copy_path = _create_excel_copy(file_path)
        if not copy_path:
            return json.dumps({"success": False, "message": f"源文件不存在: {file_path}"}, ensure_ascii=False)
        
        df = _read_table(copy_path)
        missing = [c for c in list(index_cols) + list(value_cols) if c not in df.columns]
        if missing:
            return json.dumps({
                "success": False,
                "message": f"列不存在: {missing}；实际列: {[str(c) for c in df.columns][:20]}"
            }, ensure_ascii=False)

        for col in value_cols:
            df[col] = pd.to_numeric(
                df[col].astype(str).str.replace(",", "", regex=False).str.replace("¥", "", regex=False),
                errors="coerce"
            )
        if df[value_cols].isna().all().all():
            return json.dumps({
                "success": False,
                "message": f"数值列 {value_cols} 全为空或非数值，无法聚合（请检查是否为文本型数字或公式列）"
            }, ensure_ascii=False)

        pivot_table = pd.pivot_table(
            df,
            index=index_cols,
            values=value_cols,
            aggfunc=agg_func
        )
        
        with pd.ExcelWriter(copy_path, mode='a', engine='openpyxl') as writer:
            pivot_table.to_excel(writer, sheet_name=sheet_name)
        
        result = {
            "success": True,
            "message": f"透视表创建成功，已保存到副本文件",
            "source_file": file_path,
            "output_file": copy_path,
            "shape": pivot_table.shape,
            "summary": pivot_table.head(10).to_dict()
        }
        return json.dumps(result, ensure_ascii=False, default=str)
        
    except Exception as e:
        return json.dumps({"success": False, "message": f"错误: {str(e)}"}, ensure_ascii=False)


@register_tool(timeout=60)
def excel_format(file_path: str, sheet_name: str = None, operations: dict = None):
    """Excel格式化处理。file_path: 文件路径, sheet_name: 工作表名, operations: 格式化操作字典"""
    import openpyxl
    from openpyxl.styles import Font, Alignment, PatternFill, Border, Side
    
    default_ops = {
        "header_style": True,
        "auto_filter": True,
        "column_width": True,
        "freeze_header": True
    }
    if operations:
        default_ops.update(operations)
    
    try:
        copy_path = _create_excel_copy(file_path)
        if not copy_path:
            return json.dumps({"success": False, "message": f"源文件不存在: {file_path}"}, ensure_ascii=False)
        
        wb = openpyxl.load_workbook(copy_path)
        
        if sheet_name and sheet_name in wb.sheetnames:
            ws = wb[sheet_name]
        else:
            ws = wb.active
        
        print(f"正在格式化工作表: {ws.title}")
        
        if default_ops["header_style"]:
            header_font = Font(bold=True, color="FFFFFF")
            header_fill = PatternFill(start_color="366092", end_color="366092", fill_type="solid")
            for cell in ws[1]:
                cell.font = header_font
                cell.fill = header_fill
                cell.alignment = Alignment(horizontal="center", vertical="center")
        
        if default_ops["auto_filter"]:
            ws.auto_filter.ref = ws.dimensions
        
        if default_ops["column_width"]:
            for column in ws.columns:
                max_length = 0
                column_letter = column[0].column_letter
                for cell in column:
                    try:
                        if len(str(cell.value)) > max_length:
                            max_length = len(str(cell.value))
                    except Exception:
                        pass
                adjusted_width = min(max_length + 2, 50)
                ws.column_dimensions[column_letter].width = adjusted_width
        
        if default_ops["freeze_header"]:
            ws.freeze_panes = "A2"
        
        wb.save(copy_path)
        
        result = {
            "success": True,
            "message": f"工作表 '{ws.title}' 格式化完成",
            "source_file": file_path,
            "output_file": copy_path,
            "operations_applied": [k for k, v in default_ops.items() if v]
        }
        return json.dumps(result, ensure_ascii=False)
        
    except Exception as e:
        return json.dumps({"success": False, "message": f"格式化错误: {str(e)}"}, ensure_ascii=False)


@register_tool(timeout=60)
def excel_chart_advanced(file_path: str, chart_config: dict):
    """高级Excel图表生成。file_path: Excel文件路径, chart_config: 图表配置字典"""
    import openpyxl
    from openpyxl.chart import BarChart, LineChart, PieChart, Reference
    from openpyxl.chart.label import DataLabelList

    try:
        copy_path = _create_excel_copy(file_path)
        if not copy_path:
            return json.dumps({"success": False, "message": f"源文件不存在: {file_path}"}, ensure_ascii=False)
        
        wb = openpyxl.load_workbook(copy_path)
        
        chart_type = chart_config.get('type', 'bar')
        chart_title = chart_config.get('title', '数据图表')
        data_sheet = chart_config.get('data_sheet', None)
        
        if data_sheet and data_sheet in wb.sheetnames:
            ws = wb[data_sheet]
        else:
            ws = wb.active
        
        if chart_type == "bar":
            chart = BarChart()
        elif chart_type == "line":
            chart = LineChart()
        elif chart_type == "pie":
            chart = PieChart()
        else:
            chart = BarChart()
        
        chart.title = chart_title
        chart.style = 13
        
        if chart_type != "pie":
            chart.legend.position = "r"
            chart.show_blanks_as = "gap"
        
        min_col = chart_config.get('min_col', 2)
        min_row = chart_config.get('min_row', 1)
        max_col = chart_config.get('max_col', ws.max_column)
        max_row = chart_config.get('max_row', ws.max_row)
        
        data = Reference(ws, min_col=min_col, min_row=min_row, max_col=max_col, max_row=max_row)
        cats = Reference(ws, min_col=min_col-1, min_row=min_row+1, max_row=max_row)
        
        chart.add_data(data, titles_from_data=True)
        if chart_type != "pie":
            chart.set_categories(cats)
        
        chart_sheet_name = chart_config.get('sheet_name', f"{chart_title}_{chart_type}")
        if chart_sheet_name in wb.sheetnames:
            del wb[chart_sheet_name]
        
        chart_ws = wb.create_sheet(chart_sheet_name)
        chart_ws.add_chart(chart, "A1")
        
        wb.save(copy_path)
        
        result = {
            "success": True,
            "message": f"图表已生成并保存到工作表: {chart_sheet_name}",
            "source_file": file_path,
            "output_file": copy_path,
            "chart_sheet": chart_sheet_name,
            "chart_type": chart_type,
            "title": chart_title
        }
        return json.dumps(result, ensure_ascii=False)
        
    except Exception as e:
        return json.dumps({"success": False, "message": f"图表生成错误: {str(e)}"}, ensure_ascii=False)


@register_tool(timeout=120)
def excel_batch_process(directory: str, operations: list = None):
    """批量处理Excel文件。directory: 文件夹路径, operations: 操作列表"""
    import os
    import pandas as pd
    from pathlib import Path

    try:
        directory_path = Path(directory)
        excel_files = list(directory_path.glob("*.xlsx")) + list(directory_path.glob("*.xls"))
        
        print(f"找到 {len(excel_files)} 个Excel文件")
        
        results = []
        for file_path in excel_files:
            try:
                file_info = {
                    "文件名": file_path.name,
                    "文件大小": f"{file_path.stat().st_size / 1024:.1f}KB",
                    "修改时间": pd.to_datetime(file_path.stat().st_mtime, unit='s').strftime('%Y-%m-%d %H:%M')
                }
                
                xl = pd.ExcelFile(file_path)
                file_info["工作表数量"] = len(xl.sheet_names)
                file_info["工作表名称"] = xl.sheet_names
                
                for sheet_name in xl.sheet_names:
                    df = pd.read_excel(file_path, sheet_name=sheet_name, nrows=5)
                    sheet_info = {
                        "工作表": sheet_name,
                        "行数": len(pd.read_excel(file_path, sheet_name=sheet_name)),
                        "列数": len(df.columns),
                        "列名": list(df.columns)
                    }
                    file_info[f"Sheet_{sheet_name}"] = sheet_info
                
                if operations:
                    copy_path = _create_excel_copy(str(file_path))
                    if not copy_path:
                        file_info["处理状态"] = "源文件不存在"
                        results.append(file_info)
                        continue
                    
                    file_info["源文件"] = str(file_path)
                    file_info["输出文件"] = copy_path
                    
                    processed_df = pd.read_excel(copy_path)
                    applied_ops = []
                    
                    for op in operations:
                        op_type = op.get('type')
                        if op_type == 'filter':
                            column = op.get('column')
                            value = op.get('value')
                            processed_df = processed_df[processed_df[column] == value]
                            applied_ops.append(f"过滤 {column}={value}")
                        elif op_type == 'sort':
                            column = op.get('column')
                            ascending = op.get('ascending', True)
                            processed_df = processed_df.sort_values(column, ascending=ascending)
                            applied_ops.append(f"排序 {column} {'升序' if ascending else '降序'}")
                        elif op_type == 'drop_na':
                            processed_df = processed_df.dropna()
                            applied_ops.append("删除空值")
                        elif op_type == 'rename_columns':
                            mapping = op.get('mapping')
                            processed_df = processed_df.rename(columns=mapping)
                            applied_ops.append(f"重命名列 {list(mapping.keys())}")
                    
                    if applied_ops:
                        file_info["应用操作"] = applied_ops
                        processed_df.to_excel(copy_path, index=False)
                        file_info["处理后行数"] = len(processed_df)
                
                results.append(file_info)
                
            except Exception as e:
                print(f"处理文件 {file_path.name} 时出错: {str(e)}")
        
        summary_df = pd.DataFrame([{
            "文件名": r["文件名"],
            "文件大小": r["文件大小"],
            "工作表数": r["工作表数量"]
        } for r in results])
        
        print("\n批量处理完成!")
        print("\n文件汇总:")
        print(summary_df)
        
        output_file = directory_path / "批量处理报告.xlsx"
        with pd.ExcelWriter(output_file, engine='openpyxl') as writer:
            summary_df.to_excel(writer, sheet_name='汇总', index=False)
            
            for i, result in enumerate(results):
                detail_df = pd.DataFrame([{
                    "文件名": result["文件名"],
                    "文件大小": result["文件大小"],
                    "工作表数量": result["工作表数量"],
                    "工作表名称": ", ".join(result["工作表名称"])
                }])
                detail_df.to_excel(writer, sheet_name=f"文件_{i+1}", index=False)
        
        result = {
            "success": True,
            "message": f"批量处理完成，共处理 {len(results)} 个文件",
            "files_processed": len(results),
            "output_file": str(output_file),
            "summary": summary_df.to_dict(orient='records')
        }
        return json.dumps(result, ensure_ascii=False, default=str)
        
    except Exception as e:
        return json.dumps({"success": False, "message": f"批量处理错误: {str(e)}"}, ensure_ascii=False)


# ==================== Excel 基础操作工具 ====================

@register_tool(timeout=60)
def excel_read(file_path: str, sheet_name: str = None, max_rows: int = 100,
               start_row: int = 0, header_row: int = None, offset: int = 0):
    """读取Excel/CSV数据，返回JSON。file_path: 文件路径, sheet_name: 工作表名(默认第一个), max_rows: 本次最多返回行数(预览上限50), start_row: 兼容旧参数(等价于 header_row), header_row: 表头所在行(0基；省略时自动探测标题行), offset: 数据起始偏移(0基，配合 next_cursor 继续分页)"""
    # 敏感系统路径读取拦截（P0/BLOCK，纵深防御）
    from core.safety_policy import match_sensitive_read_root
    _sensitive_hit = match_sensitive_read_root(str(file_path))
    if _sensitive_hit:
        return json.dumps({
            "success": False,
            "message": f"安全策略：禁止读取系统目录文件（{_sensitive_hit}）。该路径受硬保护，不允许读取。"
        }, ensure_ascii=False)

    import pandas as pd

    try:
        if not os.path.exists(file_path):
            return json.dumps({"success": False, "message": f"文件不存在: {file_path}"}, ensure_ascii=False)

        warnings = []
        # 表头定位：显式 header_row > 旧参数 start_row > 自动探测
        auto_detected = False
        if header_row is not None:
            hr = max(int(header_row), 0)
        elif start_row:
            hr = max(int(start_row), 0)
        else:
            hr = _detect_header_row(file_path, sheet_name)
            auto_detected = hr != 0
            if auto_detected:
                warnings.append(
                    f"检测到表头在第 {hr + 1} 行（前 {hr} 行为标题/说明），已按该行解析；可用 header_row 显式覆盖"
                )

        df = _read_table(file_path, sheet_name=sheet_name, header_row=hr)

        # 全空列告警：公式列未在 Excel 中重算保存时会是空值
        empty_cols = [str(c) for c in df.columns if df[c].isna().all()]
        if empty_cols:
            warnings.append(f"列 {empty_cols} 全为空：若源文件为公式列且未重算保存，读取结果会是空值")

        total = _count_total_rows(file_path, sheet_name)
        try:
            offset = max(0, int(offset or 0))
        except (TypeError, ValueError):
            offset = 0
        try:
            max_rows = max(1, int(max_rows))
        except (TypeError, ValueError):
            max_rows = 100
        preview_cap = min(max_rows, 50)

        page_df = df.iloc[offset: offset + preview_cap]
        records = []
        for row in page_df.to_dict(orient="records"):
            records.append({k: (None if pd.isna(v) else v) for k, v in row.items()})
        next_offset = offset + len(records)
        has_more = next_offset < len(df)
        if has_more:
            warnings.append(
                f"已返回第 {offset + 1}-{next_offset} 行（共 {len(df)} 行数据）；可用 offset={next_offset} 继续分页，或优先用聚合工具直接获取汇总"
            )

        # 数值列汇总（让模型优先拿结论，而不是把明细全部搬进上下文）
        summary = {}
        try:
            numeric_cols = [c for c in df.columns if pd.api.types.is_numeric_dtype(df[c]) and not pd.api.types.is_bool_dtype(df[c])][:10]
            for c in numeric_cols:
                s = pd.to_numeric(df[c], errors="coerce").dropna()
                if len(s) > 0:
                    summary[str(c)] = {
                        "count": int(s.count()),
                        "sum": round(float(s.sum()), 4),
                        "mean": round(float(s.mean()), 4),
                        "min": round(float(s.min()), 4),
                        "max": round(float(s.max()), 4),
                    }
        except Exception:
            summary = {}

        result = {
            "success": True,
            "message": "读取成功",
            "shape": {"rows": len(df), "columns": len(df.columns)},
            "columns": [str(c) for c in df.columns],
            "header_row": hr,
            "header_auto_detected": auto_detected,
            "data": records,
            "offset": offset,
            "rows_returned": len(records),
            "total_rows": total if total is not None else (hr + 1 + len(df)),
            "data_truncated": has_more,
            "truncated": has_more,
            "next_cursor": {"offset": next_offset, "max_rows": preview_cap} if has_more else None,
            "summary": summary,
            "warnings": warnings,
        }
        return json.dumps(result, ensure_ascii=False, default=str)

    except Exception as e:
        return json.dumps({"success": False, "message": f"读取错误: {str(e)}"}, ensure_ascii=False)


@register_tool(timeout=60)
def excel_write(file_path: str, data: list, sheet_name: str = "Sheet1", mode: str = "write", header: bool = True):
    """写入数据到Excel。file_path: 文件路径, data: 数据列表(字典或列表), sheet_name: 工作表名, mode: write(覆盖)/append(追加)/new_sheet(新建Sheet), header: 是否写入表头"""
    import pandas as pd

    try:
        df = pd.DataFrame(data)
        
        if mode == "write":
            df.to_excel(file_path, sheet_name=sheet_name, index=False, header=header)
        elif mode == "append":
            with pd.ExcelWriter(file_path, mode='a', engine='openpyxl', if_sheet_exists='replace') as writer:
                df.to_excel(writer, sheet_name=sheet_name, index=False, header=header)
        elif mode == "new_sheet":
            with pd.ExcelWriter(file_path, mode='a', engine='openpyxl') as writer:
                df.to_excel(writer, sheet_name=sheet_name, index=False, header=header)
        
        result = {
            "success": True,
            "message": f"写入成功，共 {len(df)} 行",
            "rows_written": len(df),
            "columns": list(df.columns)
        }
        return json.dumps(result, ensure_ascii=False, default=str)
        
    except Exception as e:
        return json.dumps({"success": False, "message": f"写入错误: {str(e)}"}, ensure_ascii=False)


@register_tool(timeout=120)
def excel_merge(file_paths: list, output_path: str, strategy: str = "concat", join_key: str = None):
    """合并多个Excel文件。file_paths: 文件路径列表, output_path: 输出文件路径, strategy: concat(纵向合并)/merge(主键合并), join_key: 合并主键(strategy=merge时必填)"""
    import pandas as pd

    try:
        if strategy == "concat":
            dfs = []
            for fp in file_paths:
                df = _read_table(fp)
                df['source_file'] = os.path.basename(fp)
                dfs.append(df)
            merged_df = pd.concat(dfs, ignore_index=True)
        
        elif strategy == "merge":
            if not join_key:
                return json.dumps({"success": False, "message": "merge策略需要指定join_key"}, ensure_ascii=False)
            
            merged_df = _read_table(file_paths[0])
            for fp in file_paths[1:]:
                df = _read_table(fp)
                merged_df = pd.merge(merged_df, df, on=join_key, how='outer')
        
        merged_df.to_excel(output_path, index=False)
        
        result = {
            "success": True,
            "message": f"合并成功，共 {len(merged_df)} 行",
            "source_files": file_paths,
            "output_file": output_path,
            "files_merged": len(file_paths),
            "rows": len(merged_df),
            "columns": list(merged_df.columns)
        }
        return json.dumps(result, ensure_ascii=False, default=str)
        
    except Exception as e:
        return json.dumps({"success": False, "message": f"合并错误: {str(e)}"}, ensure_ascii=False)


@register_tool(timeout=60)
def excel_convert(input_path: str, output_format: str = "csv"):
    """Excel格式转换。input_path: 输入文件路径(.xlsx/.xls/.csv), output_format: csv/excel"""
    import pandas as pd

    try:
        file_ext = os.path.splitext(input_path)[1].lower()
        
        if file_ext in ['.xlsx', '.xls']:
            df = _read_table(input_path)
            if output_format == "csv":
                output_path = os.path.splitext(input_path)[0] + ".csv"
                df.to_csv(output_path, index=False, encoding='utf-8-sig')
            else:
                output_path = input_path
        elif file_ext == '.csv':
            df = _read_table(input_path)
            if output_format == "excel":
                output_path = os.path.splitext(input_path)[0] + ".xlsx"
                df.to_excel(output_path, index=False)
            else:
                output_path = input_path
        else:
            return json.dumps({
                "success": False,
                "message": f"不支持的输入格式: {file_ext}（仅支持 .xlsx/.xls/.csv）"
            }, ensure_ascii=False)
        
        result = {
            "success": True,
            "message": f"转换完成",
            "input_file": input_path,
            "output_file": output_path,
            "rows": len(df),
            "columns": len(df.columns)
        }
        return json.dumps(result, ensure_ascii=False, default=str)
        
    except Exception as e:
        return json.dumps({"success": False, "message": f"转换错误: {str(e)}"}, ensure_ascii=False)


@register_tool(timeout=60)
def excel_formula(file_path: str, sheet_name: str, cell: str, formula: str):
    """插入Excel公式。file_path: 文件路径, sheet_name: 工作表名, cell: 单元格位置(如A1), formula: 公式(如=SUM(B1:B10))"""
    import openpyxl

    try:
        copy_path = _create_excel_copy(file_path)
        if not copy_path:
            return json.dumps({"success": False, "message": f"源文件不存在: {file_path}"}, ensure_ascii=False)
        
        wb = openpyxl.load_workbook(copy_path)
        ws = wb[sheet_name] if sheet_name in wb.sheetnames else wb.active
        
        ws[cell] = formula
        wb.save(copy_path)
        
        result = {
            "success": True,
            "message": f"公式已插入到 {sheet_name}!{cell}",
            "source_file": file_path,
            "output_file": copy_path,
            "formula": formula
        }
        return json.dumps(result, ensure_ascii=False, default=str)
        
    except Exception as e:
        return json.dumps({"success": False, "message": f"公式插入错误: {str(e)}"}, ensure_ascii=False)


@register_tool(timeout=60)
def excel_conditional_format(file_path: str, sheet_name: str, cell_range: str, condition_type: str, rule: dict, style: dict = None):
    """设置条件格式。file_path: 文件路径, sheet_name: 工作表名, cell_range: 单元格范围(如A1:C10), condition_type: cellIs/greaterThan/lessThan/between/containsText, rule: 条件规则, style: 样式"""
    import openpyxl
    from openpyxl.formatting.rule import FormulaRule, CellIsRule
    from openpyxl.styles import PatternFill, Font, Border, Side

    try:
        copy_path = _create_excel_copy(file_path)
        if not copy_path:
            return json.dumps({"success": False, "message": f"源文件不存在: {file_path}"}, ensure_ascii=False)
        
        wb = openpyxl.load_workbook(copy_path)
        ws = wb[sheet_name] if sheet_name in wb.sheetnames else wb.active
        
        default_style = {
            "fill_color": "FFFF00",
            "font_color": "FF0000",
            "bold": False
        }
        if style:
            default_style.update(style)
        
        fill = PatternFill(start_color=default_style["fill_color"], end_color=default_style["fill_color"], fill_type="solid")
        font = Font(color=default_style["font_color"], bold=default_style["bold"])
        
        if condition_type == "cellIs":
            rule_type = rule.get('type', 'equal')
            value = rule.get('value', 0)
            ws.conditional_formatting.add(
                cell_range,
                CellIsRule(operator=rule_type, formula=[f'"{value}"' if isinstance(value, str) else str(value)],
                          stopIfTrue=True, fill=fill, font=font)
            )
        elif condition_type == "greaterThan":
            ws.conditional_formatting.add(
                cell_range,
                CellIsRule(operator='greaterThan', formula=[str(rule.get('value', 0))],
                          stopIfTrue=True, fill=fill, font=font)
            )
        elif condition_type == "lessThan":
            ws.conditional_formatting.add(
                cell_range,
                CellIsRule(operator='lessThan', formula=[str(rule.get('value', 0))],
                          stopIfTrue=True, fill=fill, font=font)
            )
        elif condition_type == "between":
            min_val = rule.get('min', 0)
            max_val = rule.get('max', 100)
            ws.conditional_formatting.add(
                cell_range,
                CellIsRule(operator='between', formula=[str(min_val), str(max_val)],
                          stopIfTrue=True, fill=fill, font=font)
            )
        elif condition_type == "containsText":
            text = rule.get('text', '')
            ws.conditional_formatting.add(
                cell_range,
                FormulaRule(formula=[f'=ISNUMBER(SEARCH("{text}",{cell_range.split(":")[0]}))'],
                          stopIfTrue=True, fill=fill, font=font)
            )
        
        wb.save(copy_path)
        
        result = {
            "success": True,
            "message": f"条件格式已应用到 {sheet_name}!{cell_range}",
            "source_file": file_path,
            "output_file": copy_path,
            "condition_type": condition_type,
            "rule": rule
        }
        return json.dumps(result, ensure_ascii=False, default=str)
        
    except Exception as e:
        return json.dumps({"success": False, "message": f"条件格式错误: {str(e)}"}, ensure_ascii=False)