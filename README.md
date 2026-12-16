# My feeds

Some news sites have no working RSS feed. This project reads their news pages
every 2 hours and turns them into feeds for Feedly or any other feed reader.

| Site | Feed address |
| --- | --- |
| Warhammer Community | https://cyberakuma13.github.io/my-feeds/warhammer-community.xml |
| Magic: The Gathering News | https://cyberakuma13.github.io/my-feeds/magic-news.xml |

To follow one, copy its address, paste it into Feedly's search box, and press
**Follow**.

## What happens by itself

- GitHub runs the feed maker every 2 hours. No computer of yours needs to be on.
- Each article appears with its title, a short summary, a picture and a link to
  the original site. The full article is never copied.
- Articles that were already seen are remembered, so they never show up as new
  again and their dates don't change.

## If a feed breaks

GitHub emails you, and an issue titled **A feed is broken** appears in the
[Issues tab](https://github.com/cyberakuma13/my-feeds/issues) saying which site
has the problem. Articles already in the feed stay there.

It usually means the site changed its layout. Sometimes the site was only down
for a while, and then the issue closes itself on the next run that works. If it
stays open for a day, open Claude and say:

> My feed maker at github.com/cyberakuma13/my-feeds has a broken feed. Read the
> open issue and fix it.

## Run it right now

Open the [Actions tab](https://github.com/cyberakuma13/my-feeds/actions/workflows/update-feeds.yml),
press **Run workflow**, then the green **Run workflow** button. It takes about a
minute.

## Adding a new site

The easy way is to ask Claude:

> Add https://www.example.com/news to my feed maker at
> github.com/cyberakuma13/my-feeds. Follow the README.

To do it by hand:

1. Open the site's news page and click two or three articles. Look for the part
   of the address they share, such as `/news/12345/some-title`.
2. In `feeds.yaml`, copy the example block at the bottom, remove the `# ` at the
   start of each line, and fill in:
   - `id`: a short name with no spaces. It becomes the feed's file name.
   - `title` and `homepage`: the site's name and address.
   - `urls`: the page or pages that list the news.
   - `link_pattern`: the shape of an article's address. In the example, `\d+`
     means "a number" and `[^/]+` means "anything up to the next slash".
3. Test it. This shows what the feed maker finds and changes nothing:

   ```
   python feedmaker.py --test --only your-id
   ```

4. Save the change to GitHub and run the workflow. The new feed's address is
   `https://cyberakuma13.github.io/my-feeds/your-id.xml`.

If the test finds 0 articles although the page clearly has some, the page
probably needs a real browser to load. Add `browser: true` to the block. To test
that on your own computer, first run `pip install playwright` and
`playwright install chromium`. GitHub installs it by itself when a site needs it.

If the articles have no picture or time, add `article_page: {}` to the block.
Each new article's own page is then opened once to look for them.

## What's in here

| File | What it is |
| --- | --- |
| `feeds.yaml` | The list of sites. The only file to edit when adding one. |
| `feedmaker.py` | The program that reads the sites and writes the feeds. |
| `docs/` | The finished feeds, which GitHub publishes. |
| `state/` | The memory of articles already seen. Please don't delete it. |
| `.github/workflows/update-feeds.yml` | Tells GitHub when to run and what to do if something breaks. |
