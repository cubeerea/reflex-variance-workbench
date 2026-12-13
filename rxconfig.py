import os

import reflex as rx

config = rx.Config(
    app_name="workbench",
    # SQLite for zero-config local runs; set DATABASE_URL for Postgres in deployment.
    db_url=os.environ.get("DATABASE_URL", "sqlite:///reflex.db"),
    plugins=[
        rx.plugins.SitemapPlugin(),
        rx.plugins.TailwindV4Plugin(),
        rx.plugins.RadixThemesPlugin(
            theme=rx.theme(appearance="dark", accent_color="violet", gray_color="slate",
                           radius="medium", scaling="95%", has_background=True),
        ),
    ],
)
