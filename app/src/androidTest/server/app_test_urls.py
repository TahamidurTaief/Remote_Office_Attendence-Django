from django.http import HttpResponse
from django.urls import path

from fieldtrack.urls import *  # noqa: F401,F403
from fieldtrack.urls import urlpatterns as pages


def broken(request):
    return HttpResponse('<h1>Bad gateway</h1>', status=502)


def table(request):
    answer = HttpResponse('Name,Days\nRahim,21\n', content_type='text/csv')
    answer['Content-Disposition'] = 'attachment; filename="from-server.csv"'
    return answer


urlpatterns = [path('app-test/broken/', broken), path('app-test/table/', table), *pages]
