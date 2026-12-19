import io
from xml.sax.saxutils import escape as xml_escape

from django.utils import timezone
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from apps.projects.models import ProjectSignOff
from apps.projects.services.status import task_effective_status


def _pdf_text(value):
    return xml_escape(str(value if value is not None else "—"))


def build_project_pdf(project) -> bytes:
    """
    Build the complete Project Work Plan PDF bytes from a prefetched Project instance.
    Expects branch, project_type, sign_off, project_managers, site_engineers,
    project_members, tasks__responsible_person, progress_logs, manpower_logs,
    and materials to be prefetched.
    """
    try:
        sign_off = project.sign_off
    except ProjectSignOff.DoesNotExist:
        sign_off = ProjectSignOff(project=project)

    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=landscape(A4),
        rightMargin=28,
        leftMargin=28,
        topMargin=28,
        bottomMargin=28,
        pageCompression=0,
    )

    styles = getSampleStyleSheet()
    elements = []

    title_style = ParagraphStyle(
        "ProjectTitle",
        parent=styles["Heading1"],
        fontSize=15,
        textColor=colors.HexColor("#111827"),
        alignment=1,
        spaceAfter=4,
    )
    section_style = ParagraphStyle(
        "SectionHeader",
        parent=styles["Heading2"],
        fontSize=10.5,
        textColor=colors.HexColor("#1F2937"),
        spaceBefore=10,
        spaceAfter=5,
        fontName="Helvetica-Bold",
    )
    body_style = ParagraphStyle(
        "BodyTextSmall",
        parent=styles["Normal"],
        fontSize=8,
        textColor=colors.HexColor("#374151"),
        leading=10.5,
    )
    body_bold = ParagraphStyle(
        "BodyBold",
        parent=body_style,
        fontName="Helvetica-Bold",
    )
    cell_style = ParagraphStyle("CellCenter", parent=body_style, alignment=1)
    cell_left = ParagraphStyle("CellLeft", parent=body_style, alignment=0)
    header_cell = ParagraphStyle(
        "HeaderCenter",
        parent=body_style,
        fontName="Helvetica-Bold",
        textColor=colors.HexColor("#374151"),
        alignment=1,
    )
    header_cell_left = ParagraphStyle(
        "HeaderLeft",
        parent=body_style,
        fontName="Helvetica-Bold",
        textColor=colors.HexColor("#374151"),
        alignment=0,
    )
    note_style = ParagraphStyle(
        "NoteSmall",
        parent=body_style,
        fontSize=7.5,
        textColor=colors.HexColor("#6B7280"),
        spaceAfter=4,
    )

    today = timezone.localdate()
    now_local = timezone.localtime(timezone.now())

    # 1. Header
    type_name = project.project_type.name if project.project_type else "Project"
    pdf_title = f"{type_name.upper()} PROJECT WORK PLAN REPORT"
    elements.append(Paragraph(_pdf_text(pdf_title), title_style))
    elements.append(
        Paragraph(
            _pdf_text(
                f"{project.name}  |  Status: {project.status}  |  Overall Progress: {project.progress_percent}%  |  "
                f"Generated: {now_local.strftime('%d %b %Y, %I:%M %p')}"
            ),
            cell_style,
        )
    )
    elements.append(Spacer(1, 10))

    # 2. Project Information Section
    elements.append(Paragraph("Project Details & Team", section_style))

    if project.status == "Completed":
        schedule_note = "Completed"
    elif project.completion_date:
        delta = (project.completion_date - today).days
        schedule_note = f"{delta} days remaining" if delta >= 0 else f"{abs(delta)} days overdue"
    else:
        schedule_note = "—"

    pm_names = ", ".join(m.full_name for m in project.project_managers.all()) or "—"
    se_names = ", ".join(m.full_name for m in project.site_engineers.all()) or "—"
    member_names = ", ".join(m.full_name for m in project.project_members.all()) or "—"

    info_data = [
        [
            Paragraph("Project Name:", body_bold),
            Paragraph(_pdf_text(project.name), body_style),
            Paragraph("Project Type:", body_bold),
            Paragraph(_pdf_text(type_name), body_style),
        ],
        [
            Paragraph("Status / Progress:", body_bold),
            Paragraph(_pdf_text(f"{project.status} ({project.progress_percent}%)"), body_style),
            Paragraph("Branch:", body_bold),
            Paragraph(_pdf_text(project.branch.name if project.branch else "—"), body_style),
        ],
        [
            Paragraph("Client:", body_bold),
            Paragraph(_pdf_text(project.client_name or "—"), body_style),
            Paragraph("Consultant:", body_bold),
            Paragraph(_pdf_text(project.consultant or "—"), body_style),
        ],
        [
            Paragraph("Main Contractor:", body_bold),
            Paragraph(_pdf_text(project.main_contractor or "—"), body_style),
            Paragraph("Location:", body_bold),
            Paragraph(_pdf_text(project.location or "—"), body_style),
        ],
        [
            Paragraph("Start Date:", body_bold),
            Paragraph(_pdf_text(str(project.start_date) if project.start_date else "—"), body_style),
            Paragraph("Completion Date:", body_bold),
            Paragraph(
                _pdf_text(
                    f"{project.completion_date} ({schedule_note})" if project.completion_date else "—"
                ),
                body_style,
            ),
        ],
        [
            Paragraph("Project Managers:", body_bold),
            Paragraph(_pdf_text(pm_names), body_style),
            Paragraph("Site Engineers:", body_bold),
            Paragraph(_pdf_text(se_names), body_style),
        ],
        [
            Paragraph("Project Members:", body_bold),
            Paragraph(_pdf_text(member_names), body_style),
            Paragraph("", body_bold),
            Paragraph("", body_style),
        ],
    ]

    if project.system_type or project.hvac_capacity_tr is not None:
        info_data.append([
            Paragraph("System Type:", body_bold),
            Paragraph(_pdf_text(project.system_type or "—"), body_style),
            Paragraph("HVAC Capacity (TR):", body_bold),
            Paragraph(
                _pdf_text(str(project.hvac_capacity_tr) if project.hvac_capacity_tr is not None else "—"),
                body_style,
            ),
        ])

    info_table = Table(info_data, colWidths=[110, 280, 110, 280])
    info_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#F9FAFB")),
        ("PADDING", (0, 0), (-1, -1), 5),
        ("ALIGN", (0, 0), (-1, -1), "LEFT"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#E5E7EB")),
    ]))
    elements.append(info_table)
    elements.append(Spacer(1, 8))

    # 3. Summary Block (effective status counts)
    tasks = list(project.tasks.all())
    summary_counts = {
        "Total": len(tasks),
        "Completed": 0,
        "In Progress": 0,
        "Under Review": 0,
        "Delayed": 0,
        "Not Started": 0,
    }
    for t in tasks:
        eff = task_effective_status(t)
        if eff in summary_counts:
            summary_counts[eff] += 1

    elements.append(Paragraph("Task Summary", section_style))
    summary_table = Table(
        [
            [
                Paragraph("Total Tasks", header_cell),
                Paragraph("Completed", header_cell),
                Paragraph("In Progress", header_cell),
                Paragraph("Under Review", header_cell),
                Paragraph("Delayed", header_cell),
                Paragraph("Not Started", header_cell),
            ],
            [
                Paragraph(str(summary_counts["Total"]), cell_style),
                Paragraph(str(summary_counts["Completed"]), cell_style),
                Paragraph(str(summary_counts["In Progress"]), cell_style),
                Paragraph(str(summary_counts["Under Review"]), cell_style),
                Paragraph(str(summary_counts["Delayed"]), cell_style),
                Paragraph(str(summary_counts["Not Started"]), cell_style),
            ],
        ],
        colWidths=[130, 130, 130, 130, 130, 130],
    )
    summary_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#F3F4F6")),
        ("PADDING", (0, 0), (-1, -1), 5),
        ("ALIGN", (0, 0), (-1, -1), "CENTER"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#E5E7EB")),
    ]))
    elements.append(summary_table)
    elements.append(Spacer(1, 8))

    # 4. Task Checklist Table (Landscape A4 usable width = 780pt)
    elements.append(Paragraph("Project Task Checklist", section_style))
    task_headers = [
        Paragraph("SN", header_cell),
        Paragraph("Activity", header_cell_left),
        Paragraph("Responsible", header_cell_left),
        Paragraph("Plan Start", header_cell),
        Paragraph("Plan Finish", header_cell),
        Paragraph("Act Start", header_cell),
        Paragraph("Act Finish", header_cell),
        Paragraph("Prog %", header_cell),
        Paragraph("Status", header_cell),
        Paragraph("Milestone", header_cell),
        Paragraph("Remarks", header_cell_left),
    ]
    task_data = [task_headers]
    for idx, task in enumerate(tasks, 1):
        task_data.append([
            Paragraph(_pdf_text(str(idx)), cell_style),
            Paragraph(_pdf_text(task.activity), cell_left),
            Paragraph(_pdf_text(task.responsible_person.full_name if task.responsible_person else "—"), cell_left),
            Paragraph(_pdf_text(str(task.planned_start) if task.planned_start else "—"), cell_style),
            Paragraph(_pdf_text(str(task.planned_finish) if task.planned_finish else "—"), cell_style),
            Paragraph(_pdf_text(str(task.actual_start) if task.actual_start else "—"), cell_style),
            Paragraph(_pdf_text(str(task.actual_finish) if task.actual_finish else "—"), cell_style),
            Paragraph(_pdf_text(f"{task.progress_percent}%"), cell_style),
            Paragraph(_pdf_text(task_effective_status(task)), cell_style),
            Paragraph("Yes" if task.is_milestone else "—", cell_style),
            Paragraph(_pdf_text(task.remarks or "—"), cell_left),
        ])
    task_table = Table(
        task_data,
        colWidths=[24, 140, 88, 56, 56, 56, 56, 38, 62, 44, 160],
        repeatRows=1,
    )
    task_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#F3F4F6")),
        ("PADDING", (0, 0), (-1, -1), 4),
        ("ALIGN", (0, 0), (-1, -1), "CENTER"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#E5E7EB")),
    ]))
    elements.append(task_table)
    elements.append(Spacer(1, 8))

    # 5. Daily Progress Logs (latest 100)
    all_prog_logs = list(project.progress_logs.all())
    prog_logs = all_prog_logs[:100]
    elements.append(Paragraph("Daily Progress Logs", section_style))
    if len(all_prog_logs) > 100:
        elements.append(Paragraph("Showing latest 100 entries; export CSV for all.", note_style))
    prog_headers = [
        Paragraph("Date", header_cell),
        Paragraph("Supervisor", header_cell_left),
        Paragraph("Manpower", header_cell),
        Paragraph("Planned Work", header_cell_left),
        Paragraph("Completed Work", header_cell_left),
        Paragraph("Delay Reason", header_cell_left),
    ]
    prog_data = [prog_headers]
    for log in prog_logs:
        mp_val = str(log.manpower_count) if log.manpower_count is not None else "—"
        prog_data.append([
            Paragraph(_pdf_text(str(log.date)), cell_style),
            Paragraph(_pdf_text(log.supervisor_name), cell_left),
            Paragraph(_pdf_text(mp_val), cell_style),
            Paragraph(_pdf_text(log.planned_work), cell_left),
            Paragraph(_pdf_text(log.completed_work), cell_left),
            Paragraph(_pdf_text(log.delay_reason or "—"), cell_left),
        ])
    prog_table = Table(prog_data, colWidths=[64, 100, 56, 200, 200, 160], repeatRows=1)
    prog_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#F3F4F6")),
        ("PADDING", (0, 0), (-1, -1), 4),
        ("ALIGN", (0, 0), (-1, -1), "CENTER"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#E5E7EB")),
    ]))
    elements.append(prog_table)
    elements.append(Spacer(1, 8))

    # 6. Manpower Deployment (latest 100)
    all_man_logs = list(project.manpower_logs.all())
    man_logs = all_man_logs[:100]
    elements.append(Paragraph("Manpower Deployment Requirements", section_style))
    if len(all_man_logs) > 100:
        elements.append(Paragraph("Showing latest 100 entries; export CSV for all.", note_style))
    man_headers = [
        Paragraph("Date", header_cell),
        Paragraph("Trade", header_cell_left),
        Paragraph("Required Count", header_cell),
        Paragraph("Present Count", header_cell),
    ]
    man_data = [man_headers]
    for log in man_logs:
        req_val = str(log.required_count) if log.required_count is not None else "—"
        pres_val = str(log.present_count) if log.present_count is not None else "—"
        man_data.append([
            Paragraph(_pdf_text(str(log.date)), cell_style),
            Paragraph(_pdf_text(log.trade), cell_left),
            Paragraph(_pdf_text(req_val), cell_style),
            Paragraph(_pdf_text(pres_val), cell_style),
        ])
    man_table = Table(man_data, colWidths=[100, 380, 150, 150], repeatRows=1)
    man_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#F3F4F6")),
        ("PADDING", (0, 0), (-1, -1), 4),
        ("ALIGN", (0, 0), (-1, -1), "CENTER"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#E5E7EB")),
    ]))
    elements.append(man_table)
    elements.append(Spacer(1, 8))

    # 7. Material Tracking (highlight Balance when received < required)
    elements.append(Paragraph("Material Tracking", section_style))
    mat_headers = [
        Paragraph("Material Name", header_cell_left),
        Paragraph("Unit", header_cell),
        Paragraph("Required Qty", header_cell),
        Paragraph("Received Qty", header_cell),
        Paragraph("Balance", header_cell),
        Paragraph("Remarks", header_cell_left),
    ]
    mat_data = [mat_headers]
    mat_style_cmds = [
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#F3F4F6")),
        ("PADDING", (0, 0), (-1, -1), 4),
        ("ALIGN", (0, 0), (-1, -1), "CENTER"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#E5E7EB")),
    ]
    for row_idx, mat in enumerate(project.materials.all(), start=1):
        mat_data.append([
            Paragraph(_pdf_text(mat.material_name), cell_left),
            Paragraph(_pdf_text(mat.unit), cell_style),
            Paragraph(_pdf_text(str(mat.required_qty)), cell_style),
            Paragraph(_pdf_text(str(mat.received_qty)), cell_style),
            Paragraph(_pdf_text(str(mat.balance)), cell_style),
            Paragraph(_pdf_text(mat.remarks or "—"), cell_left),
        ])
        if mat.received_qty < mat.required_qty:
            mat_style_cmds.append(("BACKGROUND", (4, row_idx), (4, row_idx), colors.HexColor("#FEE2E2")))
            mat_style_cmds.append(("TEXTCOLOR", (4, row_idx), (4, row_idx), colors.HexColor("#991B1B")))

    mat_table = Table(mat_data, colWidths=[220, 70, 100, 100, 100, 190], repeatRows=1)
    mat_table.setStyle(TableStyle(mat_style_cmds))
    elements.append(mat_table)
    elements.append(Spacer(1, 12))

    # 8. Sign-off Block
    elements.append(Paragraph("Project Work Plan Sign-off", section_style))

    def _sign_str(name, signed_at, allow_on_behalf=False):
        if signed_at:
            text = f"{_pdf_text(name or 'Signed')}<br/>Signed: {timezone.localtime(signed_at).strftime('%d %b %Y, %I:%M %p')}"
            if allow_on_behalf and sign_off.on_behalf and sign_off.signed_by:
                actor_label = sign_off.signed_by.email or str(sign_off.signed_by)
                text += f"<br/>signed by {_pdf_text(actor_label)} (on behalf)"
            return text
        return "Pending Sign-off"

    sign_data = [
        [
            Paragraph("<b>Project Manager</b>", cell_style),
            Paragraph("<b>Site Engineer</b>", cell_style),
            Paragraph("<b>Consultant</b>", cell_style),
            Paragraph("<b>Client Representative</b>", cell_style),
        ],
        [
            Paragraph(_sign_str(sign_off.project_manager_name, sign_off.project_manager_signed_at, True), cell_style),
            Paragraph(_sign_str(sign_off.site_engineer_name, sign_off.site_engineer_signed_at, True), cell_style),
            Paragraph(_sign_str(sign_off.consultant_name, sign_off.consultant_signed_at), cell_style),
            Paragraph(_sign_str(sign_off.client_representative_name, sign_off.client_representative_signed_at), cell_style),
        ],
    ]
    sign_table = Table(sign_data, colWidths=[195, 195, 195, 195])
    sign_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#F3F4F6")),
        ("PADDING", (0, 0), (-1, -1), 7),
        ("ALIGN", (0, 0), (-1, -1), "CENTER"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#D1D5DB")),
    ]))
    elements.append(sign_table)

    doc.build(elements)
    return buffer.getvalue()
