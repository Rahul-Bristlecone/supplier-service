from flask import Blueprint, request

from supplier_service.common.security import auth_required, current_supplier, current_user
from supplier_service.export.service import export_sheets, requested_sections

bp = Blueprint("export", __name__, url_prefix="/api")


@bp.get("/supplier/profile/export")
@auth_required
def export_my_data():
    """Export My Data (the Profile page): `sections`, comma-separated ids (service.SECTIONS; none: every section), as
    {"sheets": [{"name", "columns", "rows"}]} for the app to write as an Excel workbook. The Owner only: any other role
    gets 403 forbidden, whatever it asks for (service.py has the rules)."""
    user = current_user()
    sections = requested_sections(request.args.getlist("sections"), user.role)
    return {"sheets": export_sheets(sections, current_supplier(), user)}
