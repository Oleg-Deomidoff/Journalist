# SPDX-License-Identifier: AGPL-3.0-only
"""workflow_form.py — the settings window's form.

| node, in <panel class="Form">                | what                                             |
|----------------------------------------------|--------------------------------------------------|
| <label>                                      | the heading; what the text is and when it saves  |
| <export name="workflow" href=>               | the page the template makes                      |
| <control id="workflow_title" … TextInput>    | the template's title                             |
| <editor id="workflow_text">                  | the whole template, Jinja                        |
| <control name= class="… FormSubmit">         | save_template; reset_template, when it is no     |
|                                              | default                                          |
"""

from __future__ import annotations

from gannet.vdom.text_editor import editor
from gannet.vdom.vdom import VDOM, VTEXT
from journalist.channels import WorkflowTemplate


class WorkflowForm:
    """Made at each opening of the window."""

    def __init__(self, template: WorkflowTemplate):
        self.values: dict[str, str] = {
            "workflow_title": template.title,
            "workflow_text": template.body,
        }
        self.panel: VDOM = VDOM(b'<panel class="Form" name="workflow_form">')
        self.panel.add_fragment(b'''
            <label name="heading">Settings: the text of AgentWorkflow.md</label>
            <export name="workflow" title="AgentWorkflow" href="AgentWorkflow.md" tip="The page as an agent reads it."/>
            ''')
        title = VDOM(b'<control class="FormElement TextInput" id="workflow_title" name="title" title="template" value="">', parent=self.panel)
        title.tag.set_attrs(value=template.title)
        note = (
            "The whole page is yours to change. {{ }} and {% %} (Jinja) are filled from this server's database at each read. "
            "A saved text stays as it is when a new version of Journalist brings another default."
        )
        VDOM(b'<label name="workflow_note">', VTEXT(note), parent=self.panel)
        editor(self.panel, "workflow_text", "textarea", template.body)
        self.panel.add_fragment(b'<control class="FormElement FormSubmit" name="save_template" title="Save"/>')
        if template.title != WorkflowTemplate.DEFAULT_TITLE:
            self.panel.add_fragment(b'<control class="FormElement FormSubmit" name="reset_template" title="Reset to the Default Template"/>')

    def write_value(self, name: str, value: str) -> None:
        assert name in self.values, f"a value of {name!r}"
        self.values[name] = value
