Fix worker OOM on hostile PDFs: extraction now rejects inputs over 20 MiB or 100 pages with 413 before fitz opens them.
