# Multi-scale retrieval includes default chunks

Multi-scale search now considers default-scale chunks alongside configured scales, including when only one numeric scale is configured. This restores retrieval for spreadsheets, schema documents, images, and legacy chunks indexed without multiple scales. The default leg checks for matching rows in the requested scope before running vector or text search.

Changing the configured list now excludes rows at numeric scales you remove. For example, changing `768,1536` to `768` leaves the 768 and default rows searchable. Reindex documents if you want removed-scale content indexed at a currently configured scale. Duplicate configured scales run only once each.

Reciprocal rank fusion combines ranked evidence when chunks at different scales have a clear match in their stored original text within the same document and vault. `MULTI_SCALE_RRF_K` now affects ranking when several scales contribute to a span. Each fused hit returns one original chunk record with its own ID and metadata. The record with the best available dense distance represents the span.

Known generation boundaries and ambiguous spans stay separate. Identical text repeated within the same file can match across positions if the competing hits do not reveal the ambiguity. Older IDs without a generation hash are compared only with other records whose generation is also unknown. The retrieval fix works with existing vectors.
