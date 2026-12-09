import math
from django import forms
from .models import Branch, Holiday
from .utils import validate_coordinates, validate_radius_meters


TEXT_INPUT = (
    "w-full px-3 py-2.5 border border-gray-200 rounded-xl text-sm text-gray-800 "
    "focus:outline-none focus:ring-2 focus:ring-indigo-500 focus:border-transparent "
    "placeholder:text-gray-400 transition-colors"
)

SELECT_INPUT = (
    "w-full px-3 py-1.5 border border-gray-200 rounded-xl text-sm text-gray-800 bg-white "
    "focus:outline-none focus:ring-2 focus:ring-indigo-500 focus:border-transparent"
)

TEXTAREA_INPUT = (
    "w-full px-3 py-2.5 border border-gray-200 rounded-xl text-sm text-gray-800 "
    "focus:outline-none focus:ring-2 focus:ring-indigo-500 focus:border-transparent "
    "placeholder:text-gray-400 resize-none"
)

class BranchForm(forms.ModelForm):
    class Meta:
        model = Branch
        fields = ['name', 'address', 'latitude', 'longitude', 'radius_meters', 'wifi_ip', 'is_active']
        widgets = {
            'name': forms.TextInput(attrs={'class': TEXT_INPUT}),
            'address': forms.Textarea(attrs={'class': TEXTAREA_INPUT, 'rows': 3}),
            'latitude': forms.NumberInput(attrs={'class': TEXT_INPUT, 'step': '0.000001', 'placeholder': 'e.g. 23.750510'}),
            'longitude': forms.NumberInput(attrs={'class': TEXT_INPUT, 'step': '0.000001', 'placeholder': 'e.g. 90.387060'}),
            'radius_meters': forms.NumberInput(attrs={'class': TEXT_INPUT, 'min': '1', 'step': '1', 'placeholder': 'e.g. 200'}),
            'wifi_ip': forms.TextInput(attrs={'class': TEXT_INPUT}),
            'is_active': forms.CheckboxInput(attrs={'class': 'h-4 w-4 text-indigo-600 focus:ring-indigo-500 border-gray-300 rounded'}),
        }

    def clean_latitude(self):
        lat = self.cleaned_data.get('latitude')
        if lat is None:
            return lat
        try:
            f_lat = float(lat)
        except (TypeError, ValueError):
            raise forms.ValidationError('Enter a valid numeric latitude.')
        if not math.isfinite(f_lat):
            raise forms.ValidationError('Latitude must be a finite number.')
        if not (-90.0 <= f_lat <= 90.0):
            raise forms.ValidationError('Latitude must be between -90 and 90 degrees.')
        return lat

    def clean_longitude(self):
        lng = self.cleaned_data.get('longitude')
        if lng is None:
            return lng
        try:
            f_lng = float(lng)
        except (TypeError, ValueError):
            raise forms.ValidationError('Enter a valid numeric longitude.')
        if not math.isfinite(f_lng):
            raise forms.ValidationError('Longitude must be a finite number.')
        if not (-180.0 <= f_lng <= 180.0):
            raise forms.ValidationError('Longitude must be between -180 and 180 degrees.')
        return lng

    def clean_radius_meters(self):
        radius = self.cleaned_data.get('radius_meters')
        ok, valid_radius = validate_radius_meters(radius)
        if not ok:
            raise forms.ValidationError('Radius must be a positive whole number of meters (at least 1 m).')
        return valid_radius

    def clean(self):
        cleaned = super().clean()
        lat = cleaned.get('latitude')
        lng = cleaned.get('longitude')
        if (lat is None) != (lng is None):
            if lat is None and 'latitude' not in self.errors:
                self.add_error('latitude', 'Both latitude and longitude are required together.')
            if lng is None and 'longitude' not in self.errors:
                self.add_error('longitude', 'Both latitude and longitude are required together.')
            return cleaned

        if lat is not None and lng is not None:
            ok, _, _, status = validate_coordinates(lat, lng, treat_zero_pair_as_unconfigured=True)
            if not ok and status == 'unconfigured':
                self.add_error('latitude', 'Coordinates (0, 0) are treated as unconfigured. Enter the actual office coordinates.')
                self.add_error('longitude', 'Coordinates (0, 0) are treated as unconfigured. Enter the actual office coordinates.')
        return cleaned

class HolidayForm(forms.ModelForm):
    class Meta:
        model = Holiday
        fields = ['name', 'date', 'branch']
        widgets = {
            'name': forms.TextInput(attrs={'class': TEXT_INPUT, 'placeholder': 'Holiday Name'}),
            'date': forms.DateInput(format='%Y-%m-%d', attrs={'class': TEXT_INPUT, 'type': 'date'}),
            'branch': forms.Select(attrs={'class': SELECT_INPUT}),
        }
        labels = {
            'branch': 'Branch (Leave empty for all branches)',
        }
