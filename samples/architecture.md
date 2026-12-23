# Search service architecture

The search service indexes product data from the catalog database. Updates are streamed through a change feed and applied to the index within a few seconds.

Queries are served from a read replica. Results are cached for five minutes to absorb traffic spikes during sales events.
