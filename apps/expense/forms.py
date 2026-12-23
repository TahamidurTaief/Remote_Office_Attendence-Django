from fieldtrack.uploads import DOCUMENTS, MB, check_upload
from django import forms
from django.core.exceptions import ValidationError
from .models import Expense, ExpenseCategory

class ExpenseForm(forms.ModelForm):
    category = forms.ModelChoiceField(
        queryset=ExpenseCategory.objects.filter(is_active=True),
        widget=forms.Select(attrs={'class': 'w-full px-3 py-2 border rounded-lg focus:outline-none focus:ring-2 focus:ring-blue-500'})
    )

    class Meta:
        model = Expense
        fields = ['project', 'amount', 'category', 'description', 'attachment']
        widgets = {
            'project': forms.Select(attrs={'class': 'w-full px-3 py-2 border rounded-lg focus:outline-none focus:ring-2 focus:ring-blue-500'}),
            'amount': forms.NumberInput(attrs={'class': 'w-full px-3 py-2 border rounded-lg focus:outline-none focus:ring-2 focus:ring-blue-500', 'step': '0.01'}),
            'description': forms.Textarea(attrs={'class': 'w-full px-3 py-2 border rounded-lg focus:outline-none focus:ring-2 focus:ring-blue-500', 'rows': 4}),
            'attachment': forms.ClearableFileInput(attrs={'class': 'w-full px-3 py-2 border rounded-lg focus:outline-none focus:ring-2 focus:ring-blue-500'}),
        }

    def clean_attachment(self):
        attachment = self.cleaned_data.get('attachment')
        if attachment and 'attachment' in self.changed_data:
            check_upload(attachment, allowed=DOCUMENTS, max_bytes=5 * MB)
        return attachment

    def clean(self):
        cleaned_data = super().clean()
        project = cleaned_data.get('project')
        if project and project.status == 'Completed':
            raise ValidationError("Cannot link expenses to a completed project.")
        return cleaned_data
