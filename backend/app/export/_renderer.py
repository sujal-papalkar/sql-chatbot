import asyncio
import base64
import logging
import uuid
import io
import json
from datetime import datetime, date
from decimal import Decimal
from pathlib import Path
from jinja2 import Environment, FileSystemLoader

# Pandas & Excel dependencies
import pandas as pd
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter
from openpyxl.utils.dataframe import dataframe_to_rows

# Word dependencies
from docx import Document
from docx.shared import Inches, Pt, RGBColor
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.oxml.ns import qn
from docx.oxml import OxmlElement

# Matplotlib for charts
import matplotlib
matplotlib.use('Agg')  # Headless mode
import matplotlib.pyplot as plt

logger = logging.getLogger("sql_chatbot.pdf")

# Resolve absolute paths relative to this file
BASE_DIR = Path(__file__).parent.parent  # project root
REPORTS_DIR = BASE_DIR / "tmp_reports"
REPORTS_DIR.mkdir(parents=True, exist_ok=True)
TEMPLATES_DIR = BASE_DIR / "templates"

# Setup Jinja2 environment
env = Environment(loader=FileSystemLoader(str(TEMPLATES_DIR)))


def _json_serializer(obj):
    if isinstance(obj, Decimal):
        return float(obj)
    if isinstance(obj, (date, datetime)):
        return obj.isoformat()
    raise TypeError(f"Type {type(obj)} not serializable")


def _generate_module_summary(table: dict) -> str:
    """Disabled table summary text in favor of executive summary."""
    return ""


def _generate_overall_summary(serialized_data: list[dict]) -> dict:
    """
    Generate an executive summary with record counts and metric cards for the PDF header.
    """
    if not serialized_data:
        return {"text": "", "cards": []}

    summary_sentences = []
    cards = []

    total_all_records = sum(len(t.get("rows", [])) for t in serialized_data)

    if len(serialized_data) > 1:
        summary_sentences.append(
            f"This clinical report outlines <strong>{total_all_records}</strong> total records across <strong>{len(serialized_data)}</strong> datasets."
        )
        for t in serialized_data[:4]:
            t_title = t.get("title", "Data")
            t_count = len(t.get("rows", []))
            cards.append({"label": t_title, "value": str(t_count)})
    else:
        single = serialized_data[0]
        stitle = single.get("title", "Clinical Report")
        scount = len(single.get("rows", []))
        summary_sentences.append(
            f"This report outlines <strong>{scount}</strong> records for <strong>{stitle}</strong>."
        )
        cards.append({"label": stitle, "value": str(scount)})

    text = " ".join(summary_sentences)
    return {"text": text, "cards": cards}


def _render_matplotlib_chart(labels: list[str], sizes: list[float], group_col: str) -> str:
    """Helper to cleanly render and base64-encode a pie or bar chart."""
    fig, ax = plt.subplots(figsize=(6, 3.8))
    
    if len(labels) <= 5:
        colors = plt.cm.Pastel1.colors
        ax.pie(sizes, labels=labels, autopct='%1.1f%%', startangle=90, colors=colors)
        ax.axis('equal')
    else:
        sorted_pairs = sorted(zip(labels, sizes), key=lambda x: x[1], reverse=True)[:10]
        labels = [str(p[0])[:20] for p in sorted_pairs]
        sizes = [p[1] for p in sorted_pairs]
        
        ax.bar(labels, sizes, color='#3b82f6', edgecolor='#1d4ed8', width=0.6)
        plt.xticks(rotation=35, ha='right', fontsize=8)
        plt.yticks(fontsize=8)
        plt.grid(axis='y', linestyle='--', alpha=0.5)
        plt.tight_layout()
        
    display_name = group_col.replace("_", " ").title()
    plt.title(f"Distribution by {display_name}", pad=15, fontsize=10, fontweight='bold', color='#1e293b')
    
    buf = io.BytesIO()
    plt.savefig(buf, format='png', bbox_inches='tight', dpi=110)
    plt.close(fig)
    
    return base64.b64encode(buf.getvalue()).decode('utf-8')


def _generate_chart(table: dict) -> str | None:
    """
    Generate a base64 encoded pie or bar chart image based on table data.
    Option 2: Smart Filtering — skips charts for audit logs, credentials,
    and raw transaction listings, rendering charts ONLY for analytical distributions.
    """
    row_count = table.get("row_count", 0)
    columns = table.get("columns", [])
    rows = table.get("rows", [])

    if row_count == 0 or not columns or not rows:
        return None

    title = str(table.get("title", "")).lower()
    sql = str(table.get("sql", "")).lower()

    # 1. Skip charts for system, audit, credential, or raw transactional log tables
    SKIP_KEYWORDS = (
        "audit", "log", "history", "recent", "user", "role",
        "permission", "credential", "alembic", "transaction", "session"
    )
    if any(kw in title for kw in SKIP_KEYWORDS) or any(f"audit_{kw}" in sql or f"_{kw}_log" in sql for kw in ("job", "table", "record")):
        return None

    # Skip if table has technical schema columns like old_row_data, new_row_data, password_hash
    col_lowers = [str(c).lower() for c in columns]
    if any(c in col_lowers for c in ("old_row_data", "new_row_data", "password_hash", "token_hash", "access_token")):
        return None

    # Technical columns to NEVER use as chart dimensions
    TECHNICAL_EXCLUSIONS = {
        "table_name", "column_name", "schema_name", "database_name", "file_name",
        "id", "uuid", "created_by", "updated_by", "deleted_by", "token", "password",
        "hash", "ip_address", "session_id", "email", "phone", "contact_no", "address"
    }

    # 2. Check for explicit aggregate queries (e.g. SELECT category, COUNT(*) as count)
    metric_col = None
    label_col = None
    for c in columns:
        c_l = c.lower()
        if any(m in c_l for m in ("count", "total", "sum", "records", "visits", "patients", "quantity")):
            metric_col = c
        elif c_l not in TECHNICAL_EXCLUSIONS and not c_l.endswith("_id") and not c_l.endswith("_at"):
            label_col = c

    if metric_col and label_col and 2 <= len(rows) <= 25:
        labels = [str(r.get(label_col, "Unknown")) for r in rows[:15]]
        try:
            sizes = [float(r.get(metric_col, 0) or 0) for r in rows[:15]]
            if sum(sizes) > 0 and len([s for s in sizes if s > 0]) >= 2:
                return _render_matplotlib_chart(labels, sizes, label_col)
        except (ValueError, TypeError):
            pass

    # 3. Categorical distribution from raw rows (e.g. status, department, category, stage)
    # Only for datasets of reasonable size (3 to 300 records)
    if row_count < 3 or row_count > 300:
        return None

    preferred_cols = [
        "department", "category", "stage", "diagnosis_title", "status",
        "gender", "blood_group", "marital_status", "state", "city",
        "clinic_name", "specialty", "type", "frequency"
    ]

    col_lower_map = {c.lower(): c for c in columns if c.lower() not in TECHNICAL_EXCLUSIONS}
    
    group_col = None
    for pref in preferred_cols:
        if pref in col_lower_map:
            group_col = col_lower_map[pref]
            break
            
    if not group_col:
        for col in columns:
            c_low = col.lower()
            if c_low not in TECHNICAL_EXCLUSIONS and c_low.endswith("_name") and c_low not in (
                "patient_name", "user_name", "employee_name", "person_name", "doctor_name"
            ):
                group_col = col
                break
    
    if not group_col:
        return None
        
    counts = {}
    for row in rows:
        val = str(row.get(group_col, "Unknown")).strip()
        if not val or val.lower() in ("none", "null", ""):
            val = "Unknown"
        counts[val] = counts.get(val, 0) + 1
        
    # Only chart if there is meaningful diversity (2 to 15 categories)
    if len(counts) < 2 or len(counts) > 15:
        return None
        
    labels = list(counts.keys())
    sizes = [float(v) for v in counts.values()]
    return _render_matplotlib_chart(labels, sizes, group_col)


def _generate_gantt_chart(table: dict) -> str:
    """Generate a base64 encoded Gantt chart image for timeline records."""
    title = table.get("title") or "Timeline Overview"
    rows = table.get("rows", [])
    if not rows:
        return None

    import matplotlib.dates as mdates
    from datetime import datetime, date

    def parse_date(val):
        if not val or str(val).lower() in ("none", "null", ""):
            return None
        if isinstance(val, (date, datetime)):
            return val
        val_str = str(val).strip()
        for fmt in ("%Y-%m-%d", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%d-%b-%Y", "%d-%m-%Y"):
            try:
                return datetime.strptime(val_str[:10] if "T" in val_str else val_str, fmt).date()
            except ValueError:
                pass
        try:
            return datetime.fromisoformat(val_str).date()
        except ValueError:
            pass
        return None

    # Parse processes
    processes = []
    for r in rows:
        p_name = r.get("process_name") or r.get("processName") or "Process"
        start = parse_date(r.get("start_date") or r.get("startDate"))
        end = parse_date(r.get("end_date") or r.get("endDate"))
        ext = parse_date(r.get("extension_date") or r.get("extensionDate"))
        ext_reason = r.get("extension_reason") or r.get("extensionReason")
        
        if start and end:
            processes.append({
                "name": p_name,
                "start": start,
                "end": end,
                "ext": ext,
                "ext_reason": ext_reason
            })

    if not processes:
        return None

    # Sort processes by start date so timeline flows nicely from top to bottom
    processes.sort(key=lambda x: x["start"])

    # Determine date limits
    min_date = min(p["start"] for p in processes)
    max_date = max(p["ext"] if p["ext"] else p["end"] for p in processes)

    # Convert to datetime objects for matplotlib
    min_dt = datetime.combine(min_date, datetime.min.time())
    max_dt = datetime.combine(max_date, datetime.min.time())

    # Build chart
    num_processes = len(processes)
    fig, ax = plt.subplots(figsize=(10, max(3, num_processes * 1.2)))

    # Colors
    color_plan = '#3b82f6'  # Blue
    color_actual = '#10b981'  # Emerald Green
    color_ext = '#ef4444'  # Red/Delayed

    y_ticks = []
    y_labels = []

    for idx, p in enumerate(processes):
        # We invert the order so the first process is at the top
        y_pos = (num_processes - 1 - idx) * 2
        
        plan_start_num = mdates.date2num(datetime.combine(p["start"], datetime.min.time()))
        plan_end_num = mdates.date2num(datetime.combine(p["end"], datetime.min.time()))
        plan_dur = max(0.1, plan_end_num - plan_start_num)
        
        actual_end = p["ext"] if p["ext"] else p["end"]
        actual_end_num = mdates.date2num(datetime.combine(actual_end, datetime.min.time()))
        actual_dur = max(0.1, actual_end_num - plan_start_num)
        
        # Plot PLAN bar
        ax.barh(y_pos + 0.35, plan_dur, left=plan_start_num, height=0.5, color=color_plan, label='Planned' if idx == 0 else "")
        
        # Plot ACTUAL bar
        if p["ext"] and p["ext"] > p["end"]:
            # Normal part (green)
            norm_dur = plan_end_num - plan_start_num
            ax.barh(y_pos - 0.35, norm_dur, left=plan_start_num, height=0.5, color=color_actual, label='Actual' if idx == 0 else "")
            # Extended part (red/hatched)
            ext_dur = actual_end_num - plan_end_num
            ax.barh(y_pos - 0.35, ext_dur, left=plan_end_num, height=0.5, color=color_ext, hatch='//', edgecolor='#991b1b', label='Extended / Delayed' if idx == 0 else "")
        else:
            ax.barh(y_pos - 0.35, actual_dur, left=plan_start_num, height=0.5, color=color_actual, label='Actual' if idx == 0 else "")

        # Add y tick details
        y_ticks.append(y_pos)
        y_labels.append(p["name"])

    ax.set_yticks(y_ticks)
    ax.set_yticklabels(y_labels, fontsize=10, fontweight='bold')
    
    # Add horizontal separating lines between processes
    for idx in range(num_processes - 1):
        ax.axhline(y=idx * 2 + 1, color='#e2e8f0', linestyle='--', linewidth=0.5)

    # Format x-axis with date locator and formatter
    ax.xaxis.set_major_locator(mdates.AutoDateLocator())
    ax.xaxis.set_major_formatter(mdates.DateFormatter('%d-%b-%Y'))
    
    plt.xticks(rotation=15, ha='right', fontsize=9)
    
    # Grid lines for x axis
    ax.xaxis.grid(True, linestyle=':', alpha=0.6, color='#cbd5e1')
    ax.set_axisbelow(True)

    # Remove outer spines for clean look
    for spine in ('top', 'right', 'left'):
        ax.spines[spine].set_visible(False)
    ax.spines['bottom'].set_color('#cbd5e1')

    # Add legend
    ax.legend(loc='upper center', bbox_to_anchor=(0.5, -0.15), ncol=3, frameon=False, fontsize=9)

    plt.title(title, pad=15, fontsize=12, fontweight='bold', color='#1e293b')
    
    # Adjust padding to not cut off text
    plt.tight_layout()

    buf = io.BytesIO()
    plt.savefig(buf, format='png', bbox_inches='tight', dpi=120)
    plt.close(fig)

    img_base64 = base64.b64encode(buf.getvalue()).decode('utf-8')
    return img_base64



def _generate_document_name(data: list[dict], extension: str) -> str:
    """Generate a document name from the data context."""
    now = datetime.now()
    date_str = now.strftime("%Y%m%d")

    report_name = "Report"
    if data:
        first_title = data[0].get("title", "Report")
        report_name = first_title.replace(" ", "_").replace("/", "-")

    doc_id = str(uuid.uuid4())[:8]
    return f"{doc_id}_{report_name}-{date_str}.{extension}"


def _generate_pdf_sync(html_content: str, file_path: str) -> None:
    """Run Playwright synchronously — meant to be called via asyncio.to_thread()."""
    from playwright.sync_api import sync_playwright

    logger.info("Launching Playwright (sync) for PDF generation...")
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_content(html_content, wait_until="networkidle")

        page.pdf(
            path=file_path,
            format="A4",
            print_background=True,
            margin={"top": "15mm", "bottom": "15mm", "left": "15mm", "right": "15mm"},
        )
        browser.close()
    logger.info("Playwright PDF generation complete: %s", file_path)


def _generate_excel_local(data: list[dict], file_uuid: str, filepath: Path, document_name: str) -> dict:
    logger.info(f"Generating Excel report locally: {filepath}")
    wb = Workbook()
    
    if "Sheet" in wb.sheetnames:
        default_sheet = wb["Sheet"]
        wb.remove(default_sheet)

    header_fill = PatternFill(start_color="4A90D9", end_color="4A90D9", fill_type="solid")
    header_font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
    cell_font = Font(name="Calibri", size=10)
    border_side = Side(style='thin', color='DDDDDD')
    thin_border = Border(left=border_side, right=border_side, top=border_side, bottom=border_side)
    center_aligned = Alignment(horizontal="center", vertical="center", wrap_text=True)
    left_aligned = Alignment(horizontal="left", vertical="center", wrap_text=True)

    report_title = data[0].get("title", "Report") if data else "Report"

    # Overview sheet
    ws_overview = wb.create_sheet(title="Report Overview")
    ws_overview.append([report_title])
    ws_overview.append([f"Generated on: {datetime.now().strftime('%d-%b-%Y %H:%M')}"])
    ws_overview.append([f"Document: {document_name}"])
    ws_overview.append([])
    ws_overview.append(["Module Details"])
    ws_overview.append(["Section Title", "Record Count", "Summary"])
    
    ws_overview['A1'].font = Font(size=16, bold=True, color="333333")
    ws_overview['A5'].font = Font(size=14, bold=True, color="333333")
    
    for row_idx, row in enumerate(ws_overview.iter_rows(min_row=6, max_row=6), 6):
        for cell in row:
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = center_aligned

    overview_row = 7
    for idx, table in enumerate(data):
        title = table.get("title", f"Table_{idx+1}")
        safe_title = "".join([c for c in title if c.isalnum() or c in (" ", "_")]).strip()[:30]
        
        ws = wb.create_sheet(title=safe_title)
        columns = table.get("columns", [])
        rows = table.get("rows", [])
        
        ws_overview.cell(row=overview_row, column=1, value=title).font = cell_font
        ws_overview.cell(row=overview_row, column=2, value=len(rows)).font = cell_font
        ws_overview.cell(row=overview_row, column=3, value=table.get("summary", "")).font = cell_font
        overview_row += 1

        if not columns or not rows:
            ws.append(["No records found."])
            continue

        df = pd.DataFrame(rows, columns=columns)
        
        start_row = 1
        if table.get("chart_base64"):
            try:
                from openpyxl.drawing.image import Image as OpenpyxlImage
                import io
                import base64
                
                img_data = base64.b64decode(table["chart_base64"])
                img = OpenpyxlImage(io.BytesIO(img_data))
                img.width = 400
                img.height = 250
                ws.add_image(img, "A1")
                start_row = 16
            except Exception as e:
                logger.error(f"Failed to add chart to excel: {e}")

        ws.append([c.replace("_", " ").title() for c in columns])
        if start_row > 1:
            ws.move_range(f"A1:{get_column_letter(len(columns))}1", rows=start_row-1)
            
        for cell in ws[start_row]:
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = center_aligned
            cell.border = thin_border
            
        for r in dataframe_to_rows(df, index=False, header=False):
            ws.append(r)
            
        for row in ws.iter_rows(min_row=start_row+1, max_row=len(rows)+start_row):
            for cell in row:
                cell.font = cell_font
                cell.border = thin_border
                cell.alignment = left_aligned
                
        for col_idx, col in enumerate(ws.columns, 1):
            max_length = 0
            column_letter = col[0].column_letter
            for cell in col:
                try:
                    if len(str(cell.value)) > max_length:
                        max_length = len(str(cell.value))
                except:
                    pass
            adjusted_width = min(max_length + 2, 50)
            ws.column_dimensions[column_letter].width = adjusted_width

    ws_overview.column_dimensions['A'].width = 30
    ws_overview.column_dimensions['B'].width = 15
    ws_overview.column_dimensions['C'].width = 80

    wb.save(str(filepath))
    return {"file_uuid": file_uuid, "document_name": document_name, "extension": "xlsx"}


def _set_cell_background(cell, color_hex: str):
    """Set background color for a Word table cell."""
    tc = cell._tc
    tcPr = tc.get_or_add_tcPr()
    shd = OxmlElement('w:shd')
    shd.set(qn('w:val'), 'clear')
    shd.set(qn('w:color'), 'auto')
    shd.set(qn('w:fill'), color_hex)
    tcPr.append(shd)


def _generate_word_local(data: list[dict], file_uuid: str, filepath: Path, document_name: str) -> dict:
    logger.info(f"Generating Word report locally: {filepath}")
    doc = Document()
    
    report_title = data[0].get("title", "Report") if data else "Report"
    
    title_p = doc.add_heading(report_title, 0)
    title_p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    
    meta_p = doc.add_paragraph()
    meta_p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    meta_run = meta_p.add_run(f"Generated on: {datetime.now().strftime('%d-%b-%Y %H:%M')} | Document: {document_name}")
    meta_run.font.size = Pt(9)
    meta_run.font.color.rgb = RGBColor(128, 128, 128)
    
    for table in data:
        title = table.get("title", "Data")
        row_count = len(table.get("rows", []))
        columns = table.get("columns", [])
        rows = table.get("rows", [])
        summary = table.get("summary", "")
        
        doc.add_heading(f"{title} ({row_count} records)", level=1)
        
        if summary:
            summary_p = doc.add_paragraph()
            summary_run = summary_p.add_run(summary)
            summary_run.font.size = Pt(9)
            summary_run.font.italic = True
            
        if table.get("chart_base64"):
            try:
                import io
                import base64
                from docx.shared import Inches
                
                img_data = base64.b64decode(table["chart_base64"])
                img_stream = io.BytesIO(img_data)
                
                chart_p = doc.add_paragraph()
                chart_p.alignment = WD_ALIGN_PARAGRAPH.CENTER
                chart_run = chart_p.add_run()
                chart_run.add_picture(img_stream, width=Inches(5))
            except Exception as e:
                logger.error(f"Failed to add chart to word doc: {e}")
            
        if not rows:
            doc.add_paragraph("No records found.", style="Intense Quote")
            continue
            
        word_table = doc.add_table(rows=1, cols=len(columns))
        word_table.style = 'Table Grid'
        word_table.alignment = WD_TABLE_ALIGNMENT.CENTER
        
        hdr_cells = word_table.rows[0].cells
        for idx, col in enumerate(columns):
            hdr_cells[idx].text = col.replace("_", " ").title()
            _set_cell_background(hdr_cells[idx], "F5F5F5")
            for paragraph in hdr_cells[idx].paragraphs:
                for run in paragraph.runs:
                    run.font.bold = True
                    run.font.size = Pt(9)
                    
        for row in rows:
            row_cells = word_table.add_row().cells
            for idx, col in enumerate(columns):
                val = str(row.get(col, ""))
                if val == "None": val = ""
                row_cells[idx].text = val
                for paragraph in row_cells[idx].paragraphs:
                    for run in paragraph.runs:
                        run.font.size = Pt(9)
        
        doc.add_paragraph()

    doc.save(str(filepath))
    return {"file_uuid": file_uuid, "document_name": document_name, "extension": "docx"}


async def convert_file_local(tables_data: list[dict], format: str) -> dict:
    """
    Unified entry point for local file generation (Option 1).
    Generates Excel, Word, or PDF documents directly from tabular data.
    """
    logger.info(f"Local file conversion requested for format: {format}")
    
    # Deep copy/parse data to prevent mutation and handle decimals/dates
    serialized_data = json.loads(json.dumps(tables_data, default=_json_serializer))
    
    # Enhance data with summaries and charts
    for table in serialized_data:
        if "summary" not in table:
            table["summary"] = _generate_module_summary(table)
        if "chart_base64" not in table or table["chart_base64"] is None:
            if "timeline" in (table.get("title") or "").lower():
                table["chart_base64"] = _generate_gantt_chart(table)
            else:
                table["chart_base64"] = _generate_chart(table)

    ext = "pdf"
    if format.lower() == "excel":
        ext = "xlsx"
    elif format.lower() == "word":
        ext = "docx"

    file_uuid = str(uuid.uuid4())
    document_name = _generate_document_name(serialized_data, ext)
    filepath = REPORTS_DIR / f"{file_uuid}.{ext}"

    if format.lower() == "excel":
        result = await asyncio.to_thread(_generate_excel_local, serialized_data, file_uuid, filepath, document_name)
    elif format.lower() == "word":
        result = await asyncio.to_thread(_generate_word_local, serialized_data, file_uuid, filepath, document_name)
    else:
        # PDF Generation
        logo_path = BASE_DIR / "templates" / "clinic_logo.png"
        logo_base64 = ""
        if logo_path.exists():
            with open(logo_path, "rb") as f:
                logo_base64 = "data:image/png;base64," + base64.b64encode(f.read()).decode("utf-8")
        
        generated_date = datetime.now().strftime("%d-%b-%Y %H:%M")
        if len(serialized_data) == 1:
            report_title = serialized_data[0].get("title", "Clinical Analytics Report")
        else:
            report_title = "Rasayu Clinic Analytics Report"

        executive_summary = _generate_overall_summary(serialized_data)

        template = env.get_template("unit_details_report.html")
        html_content = template.render(
            data=serialized_data,
            report_title=report_title,
            executive_summary=executive_summary,
            logo_base64=logo_base64,
            document_name=document_name,
            generated_date=generated_date,
        )

        await asyncio.to_thread(_generate_pdf_sync, html_content, str(filepath))
        result = {"file_uuid": file_uuid, "document_name": document_name, "extension": "pdf"}

    return result


# ==============================================================================
# Commented Out Previous Code
# ==============================================================================
# def _generate_module_summary(table: dict) -> str:
#     """Generate a brief summary line for each module/table section."""
#     title = table.get("title", "Data")
#     row_count = table.get("row_count", 0)
#     columns = table.get("columns", [])
#     rows = table.get("rows", [])
# 
#     if row_count == 0:
#         return f"No {title.lower()} records found."
# 
#     summary_parts = [f"This section contains {row_count} {title.lower()} record{'s' if row_count != 1 else ''}."]
# 
#     title_lower = title.lower()
# 
#     if "status" in [c.lower() for c in columns] and rows:
#         status_counts = {}
#         for row in rows:
#             status_val = str(row.get("status", row.get("Status", "Unknown")))
#             status_counts[status_val] = status_counts.get(status_val, 0) + 1
#         if status_counts:
#             status_info = ", ".join(f"{v} {k}" for k, v in status_counts.items())
#             summary_parts.append(f"Status breakdown: {status_info}.")
# 
#     if any(k in title_lower for k in ["tool", "part", "customer", "supplier"]):
#         if "is_active" in [c.lower() for c in columns] and rows:
#             active_count = sum(1 for r in rows if str(r.get("is_active", "")).strip() in ("1", "True", "true"))
#             summary_parts.append(f"{active_count} active out of {row_count}.")
# 
#     if any(k in title_lower for k in ["ticket", "breakdown", "pm"]):
#         if "priority" in [c.lower() for c in columns] and rows:
#             priority_counts = {}
#             for row in rows:
#                 p = str(row.get("priority", row.get("Priority", "N/A")))
#                 priority_counts[p] = priority_counts.get(p, 0) + 1
#             if priority_counts:
#                 priority_info = ", ".join(f"{v} {k}" for k, v in priority_counts.items())
#                 summary_parts.append(f"Priority breakdown: {priority_info}.")
# 
#     return " ".join(summary_parts)
# 
# 

