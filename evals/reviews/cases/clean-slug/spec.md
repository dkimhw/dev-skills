# Slugs

1. `slug(title)` joins the runs of ASCII letters and digits in the title with single hyphens, with none at either end, and lower-cases the result.
2. Every other character, including accented letters, separates words and is dropped. "Café" gives "caf". This is accepted.
3. A title with nothing left gives an empty string. The caller handles that.
