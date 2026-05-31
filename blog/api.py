from django.contrib.postgres.search import SearchQuery, SearchRank, SearchVector
from django.db.models import Count, F, Prefetch, Q
from django.shortcuts import get_object_or_404
from ninja import Router

from blog.models import Comment, Post, Tag, User
from blog.schemas import (
    CommentCreateIn,
    CommentCreateOut,
    PostCreateIn,
    PostCreateOut,
    PostDetailOut,
    PostListOut,
    UserDetailOut,
)

router = Router()

_LIST_HARD_LIMIT = 1_000

_POST_LIST_QUERYSET = (
    Post.objects.select_related("author")
    .prefetch_related(Prefetch("tags", queryset=Tag.objects.only("id", "name", "slug")))
    .only(
        "id", "title", "view_count", "created_at",
        "author__id", "author__username", "author__display_name",
    )
)


@router.get("/posts", response=list[PostListOut])
def list_posts(request):
    return _POST_LIST_QUERYSET.filter(is_published=True).order_by("-created_at")[:_LIST_HARD_LIMIT]


@router.get("/posts/search", response=list[PostListOut])
def search_posts(request, q: str):
    query = SearchQuery(q, config="english")
    vector = SearchVector("title", "body", config="english")
    return (
        _POST_LIST_QUERYSET
        .filter(is_published=True)
        .annotate(search=vector, rank=SearchRank(vector, query))
        .filter(search=query)
        .order_by("-rank", "-created_at")
    )[:_LIST_HARD_LIMIT]


@router.get("/posts/by-tag/{slug}", response=list[PostListOut])
def posts_by_tag(request, slug: str):
    tag = get_object_or_404(Tag, slug=slug)
    return (
        tag.posts.filter(is_published=True)
        .select_related("author")
        .prefetch_related(Prefetch("tags", queryset=Tag.objects.only("id", "name", "slug")))
        .only(
            "id", "title", "view_count", "created_at",
            "author__id", "author__username", "author__display_name",
        )
        .order_by("-created_at")
    )[:_LIST_HARD_LIMIT]


@router.get("/posts/{post_id}", response=PostDetailOut)
def get_post(request, post_id: int):
    post = get_object_or_404(
        Post.objects.select_related("author").prefetch_related("tags"),
        id=post_id,
    )
    post.view_count = F("view_count") + 1
    post.save(update_fields=["view_count"])
    post.refresh_from_db(fields=["view_count"])

    comment_rows = (
        Comment.objects.filter(post_id=post_id)
        .order_by("created_at")
        .values(
            "id",
            "body",
            "created_at",
            "author_id",
            "author__username",
            "author__display_name",
        )
    )
    comments = [
        {
            "id": row["id"],
            "author": {
                "id": row["author_id"],
                "username": row["author__username"],
                "display_name": row["author__display_name"],
            },
            "body": row["body"],
            "created_at": row["created_at"],
        }
        for row in comment_rows
    ]

    return {
        "id": post.id,
        "title": post.title,
        "body": post.body,
        "author": post.author,
        "tags": list(post.tags.all()),
        "comments": comments,
        "view_count": post.view_count,
        "created_at": post.created_at,
        "updated_at": post.updated_at,
    }


@router.post("/posts", response=PostCreateOut)
def create_post(request, payload: PostCreateIn):
    author = get_object_or_404(User, id=payload.author_id)
    post = Post.objects.create(
        author=author,
        title=payload.title,
        body=payload.body,
    )
    if payload.tag_slugs:
        tags = Tag.objects.filter(slug__in=payload.tag_slugs)
        post.tags.set(tags)
    return post


@router.post("/posts/{post_id}/comments", response=CommentCreateOut)
def create_comment(request, post_id: int, payload: CommentCreateIn):
    post = get_object_or_404(Post, id=post_id)
    author = get_object_or_404(User, id=payload.author_id)
    comment = Comment.objects.create(post=post, author=author, body=payload.body)
    return comment


@router.get("/users/find", response=UserDetailOut)
def find_user_by_email(request, email: str):
    return get_object_or_404(
        User.objects.annotate(
            post_count=Count("posts"),
            comment_count=Count("comments"),
        ),
        email=email,
    )


@router.get("/users/{user_id}", response=UserDetailOut)
def get_user(request, user_id: int):
    return get_object_or_404(
        User.objects.annotate(
            post_count=Count("posts"),
            comment_count=Count("comments"),
        ),
        id=user_id,
    )
