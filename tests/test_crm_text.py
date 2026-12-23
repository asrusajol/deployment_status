"""CRM descriptions as plain text (app/services/crm_text.py)."""

from app.services.crm_text import MAX_LENGTH, html_to_text


def test_lists_and_paragraphs_keep_their_lines():
    # The CRM's own description_plain gives "Feature ListDashboardDocument list" here.
    html = "<h2>Feature List</h2><ul><li>Dashboard</li><li>Document&nbsp;list &amp; view</li></ul><p>One<br>Two</p>"
    assert html_to_text(html) == "Feature List\n- Dashboard\n- Document list & view\nOne\nTwo"


def test_ckeditor_list_items_stay_on_one_line():
    assert html_to_text("<ul><li><p>First</p></li><li><p><strong>Se</strong>cond</p></li></ul>") == "- First\n- Second"


def test_images_scripts_and_styles_leave_nothing_behind():
    html = '<figure><img src="data:image/png;base64,' + "A" * 5_000_000 + '"></figure><script>alert(1)</script><style>p{}</style><p>Text</p>'
    assert html_to_text(html) == "Text"


def test_long_text_is_cut_and_nothing_is_none():
    assert len(html_to_text("<p>" + "word " * 5000 + "</p>")) <= MAX_LENGTH + 2
    assert html_to_text("<p>" + "word " * 5000 + "</p>").endswith("…")
    assert html_to_text(None) is None and html_to_text("<p> </p>") is None
