"""The creatives library: ad ideas, their language versions and media files."""

from __future__ import annotations

from django import forms
from django.core.validators import URLValidator
from django.db import transaction
from django.db.models import Count, Max, Q

from apps.media_library.models import MediaAsset
from apps.media_library.services import create_asset, extract_image_metadata
from apps.media_library.tasks import process_media_asset

from . import review
from .models import ASPECT_RATIOS, CALLS_TO_ACTION, AdCreative, AdCreativeAsset, AdCreativeVersion, AdPlanRowCreative
from .plans import LANGUAGES

ALL_LANGUAGES = "All languages"


def language_label(code: str) -> str:
    return LANGUAGES.get(code, code.upper()) if code else ALL_LANGUAGES


def language_order(code: str) -> int:
    """The order the agency writes languages in (DE, FR, IT ...), not the alphabet's."""
    codes = list(LANGUAGES)
    return codes.index(code) if code in codes else len(codes)


def _format_order(ratio: str) -> tuple[int, str]:
    names = [name for name, _ in ASPECT_RATIOS]
    return (names.index(ratio) if ratio in names else len(names), ratio)


class _StyledForm(forms.ModelForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            field.widget.attrs["class"] = "cr-input"


class AdCreativeForm(_StyledForm):
    class Meta:
        model = AdCreative
        fields = ["name", "notes"]
        widgets = {"notes": forms.Textarea(attrs={"rows": 2})}


class AdCreativeVersionForm(_StyledForm):
    # Who is saving; named in the history when a change ends an approval.
    editor = None

    # Meta's own buttons; the wording on the ad is Meta's, in the viewer's language.
    call_to_action = forms.ChoiceField(
        label="Button", required=False, choices=[("", "Not chosen"), *CALLS_TO_ACTION.items()]
    )

    # An ad links to a web page. "www.example.org" is taken as https.
    link_url = forms.URLField(
        label="Link",
        required=False,
        max_length=2000,
        assume_scheme="https",
        validators=[
            URLValidator(schemes=["http", "https"], message="Enter a web address, such as https://example.org.")
        ],
    )

    class Meta:
        model = AdCreativeVersion
        fields = ["primary_text", "headline", "description", "link_url", "call_to_action"]
        labels = {"link_url": "Link", "call_to_action": "Button"}
        widgets = {"primary_text": forms.Textarea(attrs={"rows": 6})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["link_url"].widget.attrs["placeholder"] = "https://"

    def save(self, commit=True):
        version = super().save(commit)
        # What the client saw or approved is the text as it was. A changed
        # text is a new thing to look at.
        if self.has_changed():
            review.back_to_draft(version, getattr(self, "editor", None))
        return version


def version_forms(creative: AdCreative, data=None, editor=None) -> list[AdCreativeVersionForm]:
    versions = sorted(creative.versions.prefetch_related("assets__media"), key=lambda v: language_order(v.language))
    forms_ = [AdCreativeVersionForm(data, instance=version, prefix=f"v-{version.id}") for version in versions]
    for form in forms_:
        form.editor = editor
    return forms_


def free_languages(creative: AdCreative) -> list[tuple[str, str]]:
    """Languages the creative has no version in yet, as (code, label)."""
    taken = set(creative.versions.values_list("language", flat=True))
    if "" in taken:
        # One version for every language leaves nothing to add.
        return []
    codes = [code for code in LANGUAGES if code not in taken]
    return [(code, LANGUAGES[code]) for code in codes] + ([] if taken else [("", ALL_LANGUAGES)])


@transaction.atomic
def add_version(creative: AdCreative, language: str, copy_from: AdCreativeVersion | None = None) -> AdCreativeVersion:
    """A new language version, optionally starting from another one's text and files."""
    if language not in dict(free_languages(creative)):
        raise ValueError("This creative already has that language.")
    version = AdCreativeVersion(creative=creative, language=language)
    if copy_from is not None:
        for name in AdCreativeVersionForm.Meta.fields:
            setattr(version, name, getattr(copy_from, name))
    version.save()
    if copy_from is not None:
        AdCreativeAsset.objects.bulk_create(
            AdCreativeAsset(version=version, media_id=asset.media_id, position=asset.position)
            for asset in copy_from.assets.all()
        )
    return version


def attach_media(version: AdCreativeVersion, media: MediaAsset, user=None) -> AdCreativeAsset:
    already = version.assets.filter(media=media).first()
    if already:
        # The same file twice in one version would be the same ad twice.
        return already
    position = (version.assets.aggregate(last=Max("position"))["last"] or 0) + 1
    asset = AdCreativeAsset.objects.create(version=version, media=media, position=position)
    review.back_to_draft(version, user)
    return asset


def attach_upload(version: AdCreativeVersion, uploaded_file, user) -> AdCreativeAsset:
    """Store an uploaded file in the media library and add it to the version.

    Raises ``django.core.exceptions.ValidationError`` for a file the library refuses.
    """
    workspace = version.creative.workspace
    media = create_asset(
        organization=workspace.organization, workspace=workspace, uploaded_file=uploaded_file, uploaded_by=user
    )
    if media.is_image and not media.width:
        # The library reads the size in a background task; the format shown
        # here is that size, so a picture gets it straight away.
        size = extract_image_metadata(media.file)
        if size:
            media.width, media.height = size["width"], size["height"]
            media.save(update_fields=["width", "height"])
    process_media_asset(str(media.id))
    return attach_media(version, media, user)


def remove_asset(asset: AdCreativeAsset, user=None) -> None:
    version = asset.version
    asset.delete()
    review.back_to_draft(version, user)


def library_media(workspace, query: str = ""):
    """Pictures and videos of the media library that could go into a creative."""
    assets = MediaAsset.objects.for_workspace_with_shared(
        workspace_id=workspace.id, organization_id=workspace.organization_id
    ).filter(media_type__in=[MediaAsset.MediaType.IMAGE, MediaAsset.MediaType.VIDEO, MediaAsset.MediaType.GIF])
    if query:
        # Any part of the name: the library's own search only finds whole words.
        assets = assets.filter(Q(filename__icontains=query) | Q(title__icontains=query))
    return assets.order_by("-created_at")[:60]


def library_media_by_ids(workspace, ids: list[str]):
    return MediaAsset.objects.for_workspace_with_shared(
        workspace_id=workspace.id, organization_id=workspace.organization_id
    ).filter(id__in=ids)


def thumbnail_url(media: MediaAsset | None) -> str:
    """A small picture of a media file, "" when there is none to show."""
    if media is None:
        return ""
    if media.thumbnail:
        return media.thumbnail.url
    return media.file.url if media.is_image or media.media_type == MediaAsset.MediaType.GIF else ""


def uses(creative: AdCreative) -> list[AdPlanRowCreative]:
    """The lines that use the creative, with their plans."""
    return list(
        AdPlanRowCreative.objects.filter(creative=creative)
        .select_related("row__plan", "row__phase")
        .order_by("row__plan__name", "row__position")
    )


def summaries(workspace_id) -> list[dict]:
    """The library as a list: what each creative has, and where it is used."""
    creatives = (
        AdCreative.objects.for_workspace(workspace_id)
        .prefetch_related("versions__assets__media")
        .annotate(lines=Count("line_links", distinct=True), plans=Count("line_links__row__plan", distinct=True))
        # Said outright: a query that counts does not use the model's own ordering.
        .order_by("name")
    )
    result = []
    for creative in creatives:
        versions = sorted(creative.versions.all(), key=lambda v: language_order(v.language))
        assets = [asset for version in versions for asset in version.assets.all()]
        formats = sorted({asset.ratio for asset in assets if asset.ratio}, key=_format_order)
        result.append(
            {
                "creative": creative,
                "versions": [
                    {"label": language_label(v.language), "status": v.get_status_display(), "code": v.status}
                    for v in versions
                ],
                "formats": formats,
                "files": len(assets),
                "cover": next((asset.media for asset in assets if asset.media), None),
                "lines": creative.lines,
                "plans": creative.plans,
            }
        )
    return result
