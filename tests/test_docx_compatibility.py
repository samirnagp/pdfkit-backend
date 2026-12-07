import zipfile
from pathlib import Path

from lxml import etree

from main import normalize_docx_compatibility

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def _make_docx(path: Path) -> None:
    settings = f'''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:settings xmlns:w="{W_NS}">
  <w:compat>
    <w:useFELayout/>
    <w:compatSetting w:name="compatibilityMode" w:uri="http://schemas.microsoft.com/office/word" w:val="14"/>
    <w:compatSetting w:name="enableOpenTypeFeatures" w:uri="http://schemas.microsoft.com/office/word" w:val="1"/>
  </w:compat>
</w:settings>'''.encode()
    document = f'''<?xml version="1.0" encoding="UTF-8"?>
<w:document xmlns:w="{W_NS}"><w:body><w:p><w:r><w:t>Regression content stays intact.</w:t></w:r></w:p></w:body></w:document>'''.encode()
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as package:
        package.writestr("[Content_Types].xml", "<Types/>")
        package.writestr("word/settings.xml", settings)
        package.writestr("word/document.xml", document)


def test_removes_only_legacy_mode_and_preserves_package(tmp_path):
    docx = tmp_path / "sample.docx"
    _make_docx(docx)
    normalize_docx_compatibility(docx)

    with zipfile.ZipFile(docx) as package:
        assert package.testzip() is None
        assert "[Content_Types].xml" in package.namelist()
        root = etree.fromstring(package.read("word/settings.xml"))
        modes = root.xpath(
            ".//w:compatSetting[@w:name='compatibilityMode'][@w:val='14']",
            namespaces={"w": W_NS},
        )
        retained = root.xpath(
            ".//w:compatSetting[@w:name='enableOpenTypeFeatures'][@w:val='1']",
            namespaces={"w": W_NS},
        )
        assert not modes
        assert len(retained) == 1
        document = etree.fromstring(package.read("word/document.xml"))
        assert document.xpath("string(.//w:t)", namespaces={"w": W_NS}) == "Regression content stays intact."


def test_noop_when_legacy_mode_absent(tmp_path):
    docx = tmp_path / "sample.docx"
    _make_docx(docx)
    with zipfile.ZipFile(docx) as source:
        entries = {name: source.read(name) for name in source.namelist()}
    settings = etree.fromstring(entries["word/settings.xml"])
    for item in settings.xpath(
        ".//w:compatSetting[@w:name='compatibilityMode']",
        namespaces={"w": W_NS},
    ):
        item.getparent().remove(item)
    entries["word/settings.xml"] = etree.tostring(settings)
    with zipfile.ZipFile(docx, "w", zipfile.ZIP_DEFLATED) as target:
        for name, data in entries.items():
            target.writestr(name, data)
    before = docx.read_bytes()

    normalize_docx_compatibility(docx)

    assert docx.read_bytes() == before
