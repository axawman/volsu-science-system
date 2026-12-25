import os
import zipfile
from io import BytesIO

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.shortcuts import render, redirect, get_object_or_404
from django.template.loader import render_to_string
from django.utils.text import slugify

from .forms import WorkCreateForm, WorkEditForm, WorkVersionForm
from .models import Work, WorkSection, WorkVersion, WorkVersionFile
from .permissions import can_manage_work, can_view_work, is_publicly_available, is_works_admin, visible_works
from discussions.forms import WorkCommentForm
from discussions.models import WorkComment


@login_required
def create_work(request):
    if request.method == "POST":
        form = WorkCreateForm(request.POST, request.FILES)
        if form.is_valid():
            work = form.save(commit=False)
            work.author = request.user
            work.save()

            uploaded_files = form.cleaned_data["files"]
            version_comment = form.cleaned_data.get("comment", "")

            if uploaded_files or version_comment:
                version = WorkVersion.objects.create(
                    work=work,
                    version_number=1,
                    comment=version_comment,
                    uploaded_by=request.user,
                )

                for uploaded_file in uploaded_files:
                    WorkVersionFile.objects.create(
                        version=version,
                        file=uploaded_file,
                        original_name=uploaded_file.name,
                    )

            return redirect("my_works")
    else:
        form = WorkCreateForm()

    return render(request, "works/create_work.html", {"form": form})


@login_required
def update_work(request, work_id):
    work = get_object_or_404(Work.objects.select_related("author", "section"), id=work_id)

    if not can_manage_work(request.user, work):
        return HttpResponse("Доступ запрещен", status=403)

    if request.method == "POST":
        form = WorkEditForm(request.POST, instance=work)
        if form.is_valid():
            updated_work = form.save(commit=False)
            updated_work.author = work.author

            if "publish" in request.POST:
                updated_work.status = "published"
                messages.success(request, "Работа опубликована")
            elif "save_draft" in request.POST and updated_work.status != "published":
                updated_work.status = "draft"
                messages.success(request, "Изменения сохранены")
            else:
                messages.success(request, "Изменения сохранены")

            updated_work.save()
            return redirect("work_detail", work_id=work.id)
    else:
        form = WorkEditForm(instance=work)

    return render(request, "works/update_work.html", {
        "form": form,
        "work": work,
    })


@login_required
def upload_version(request, work_id):
    work = get_object_or_404(Work, id=work_id)

    if not can_manage_work(request.user, work):
        return HttpResponse("Доступ запрещен", status=403)

    if request.method == "POST":
        form = WorkVersionForm(request.POST, request.FILES)
        if form.is_valid():
            last_version = work.versions.first()
            next_version_number = 1 if not last_version else last_version.version_number + 1

            version = form.save(commit=False)
            version.work = work
            version.version_number = next_version_number
            version.uploaded_by = request.user
            version.save()

            for uploaded_file in form.cleaned_data["files"]:
                WorkVersionFile.objects.create(
                    version=version,
                    file=uploaded_file,
                    original_name=uploaded_file.name,
                )

            return redirect("work_detail", work_id=work.id)
    else:
        form = WorkVersionForm()

    return render(request, "works/upload_version.html", {
        "form": form,
        "work": work,
    })


@login_required
def my_works(request):
    works = Work.objects.filter(author=request.user).select_related("section").order_by("-created_at")
    return render(request, "works/my_works.html", {"works": works})


@login_required
def all_works(request):
    works = _visible_works_queryset_for_user(request.user)
    return render(request, "works/all_works.html", {"works": works})


def _visible_works_queryset_for_user(user):
    return visible_works(user).select_related("author", "author__profile", "section").order_by("-created_at")


def section_detail(request, section_id):
    section = get_object_or_404(WorkSection, id=section_id)
    works = _visible_works_queryset_for_user(request.user).filter(section=section)

    return render(request, "works/section_detail.html", {
        "section": section,
        "works": works,
    })


def _build_comment_tree(comments):
    comment_map = {}
    root_comments = []

    for comment in comments:
        comment.child_comments = []
        comment_map[comment.id] = comment

    for comment in comments:
        if comment.parent_id and comment.parent_id in comment_map:
            comment_map[comment.parent_id].child_comments.append(comment)
        else:
            root_comments.append(comment)

    root_comments.sort(key=lambda comment: comment.created_at, reverse=True)
    return root_comments


def _is_ajax(request):
    return request.headers.get("x-requested-with") == "XMLHttpRequest"


def _user_can_edit_comment(user, comment):
    return user.is_authenticated and comment.author_id == user.id


def _user_can_delete_comment(user, comment):
    return user.is_authenticated and (comment.author_id == user.id or is_works_admin(user))


def work_detail(request, work_id):
    work = get_object_or_404(Work.objects.select_related("author", "section", "author__profile"), id=work_id)

    if not can_view_work(request.user, work):
        return HttpResponse("Доступ запрещен", status=403)

    is_public = is_publicly_available(work)

    if request.method == "POST":
        if not request.user.is_authenticated:
            if _is_ajax(request):
                return JsonResponse({"error": "Чтобы оставить комментарий, нужно войти."}, status=403)
            return redirect("login")

        if not is_public:
            if _is_ajax(request):
                return JsonResponse({"error": "Комментарии разрешены только для опубликованных открытых работ."}, status=403)
            return HttpResponse("Комментарии разрешены только для опубликованных открытых работ")

        comment_form = WorkCommentForm(request.POST)
        if comment_form.is_valid():
            comment = comment_form.save(commit=False)
            comment.work = work
            comment.author = request.user

            parent_id = request.POST.get("parent_id")
            if parent_id:
                comment.parent = get_object_or_404(WorkComment, id=parent_id, work=work)

            comment.save()
            comment.child_comments = []

            if _is_ajax(request):
                html = render_to_string(
                    "works/_comment_thread.html",
                    {"comments": [comment]},
                    request=request,
                )
                return JsonResponse({
                    "html": html,
                    "comment_id": comment.id,
                    "parent_id": comment.parent_id,
                })

            response = redirect("work_detail", work_id=work.id)
            response["Location"] += f"#comment-{comment.id}"
            return response
        if _is_ajax(request):
            return JsonResponse({"errors": comment_form.errors}, status=400)
    else:
        comment_form = WorkCommentForm()

    versions = work.versions.select_related("uploaded_by", "uploaded_by__profile").prefetch_related("files").all()
    all_comments = (
        work.comments
        .select_related("author", "author__profile")
        .order_by("created_at")
    )
    comments = _build_comment_tree(all_comments)
    total_files = WorkVersionFile.objects.filter(version__work=work).count()

    return render(request, "works/work_detail.html", {
        "work": work,
        "is_publicly_available": is_public,
        "versions": versions,
        "comments": comments,
        "comment_form": comment_form,
        "total_files": total_files,
    })


@login_required
@require_POST
def edit_comment(request, work_id, comment_id):
    work = get_object_or_404(Work, id=work_id)
    comment = get_object_or_404(WorkComment, id=comment_id, work=work)

    if not _user_can_edit_comment(request.user, comment):
        if _is_ajax(request):
            return JsonResponse({"error": "Редактировать можно только свои комментарии."}, status=403)
        return HttpResponse("Доступ запрещен", status=403)

    text = request.POST.get("text", "").strip()
    if not text:
        if _is_ajax(request):
            return JsonResponse({"error": "Комментарий не может быть пустым."}, status=400)
        response = redirect("work_detail", work_id=work.id)
        response["Location"] += f"#comment-{comment.id}"
        return response

    comment.text = text
    comment.save(update_fields=["text", "updated_at"])

    if _is_ajax(request):
        return JsonResponse({"comment_id": comment.id, "text": comment.text})

    response = redirect("work_detail", work_id=work.id)
    response["Location"] += f"#comment-{comment.id}"
    return response


@login_required
@require_POST
def delete_comment(request, work_id, comment_id):
    work = get_object_or_404(Work, id=work_id)
    comment = get_object_or_404(WorkComment, id=comment_id, work=work)

    if not _user_can_delete_comment(request.user, comment):
        if _is_ajax(request):
            return JsonResponse({"error": "Недостаточно прав для удаления комментария."}, status=403)
        return HttpResponse("Доступ запрещен", status=403)

    parent_id = comment.parent_id
    comment.delete()

    if _is_ajax(request):
        return JsonResponse({"comment_id": comment_id, "parent_id": parent_id})

    response = redirect("work_detail", work_id=work.id)
    if parent_id:
        response["Location"] += f"#comment-{parent_id}"
    return response


def _ensure_work_visible_to_user(request, work):
    # Те же правила, что у страницы работы: черновик не скачать, даже если он «открытый»
    if not can_view_work(request.user, work):
        raise Http404()


@login_required
@never_cache
def download_version_archive(request, work_id, version_id):
    work = get_object_or_404(Work, id=work_id)
    _ensure_work_visible_to_user(request, work)

    version = get_object_or_404(
        WorkVersion.objects.prefetch_related("files"),
        id=version_id,
        work=work,
    )

    archive_buffer = BytesIO()
    archive_name = f"{slugify(work.title) or 'work'}-version-{version.version_number}.zip"

    with zipfile.ZipFile(archive_buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for version_file in version.files.all():
            version_file.file.open("rb")
            try:
                archive.writestr(version_file.filename, version_file.file.read())
            finally:
                version_file.file.close()

    archive_buffer.seek(0)
    return FileResponse(archive_buffer, as_attachment=True, filename=archive_name)


@never_cache
def download_version_file(request, work_id, version_id, file_id):
    work = get_object_or_404(Work, id=work_id)
    _ensure_work_visible_to_user(request, work)

    version_file = get_object_or_404(
        WorkVersionFile,
        id=file_id,
        version_id=version_id,
        version__work=work,
    )

    return FileResponse(
        version_file.file.open("rb"),
        as_attachment=True,
        filename=version_file.filename,
    )
