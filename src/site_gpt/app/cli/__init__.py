"""Small command-line helpers that ship with the application.

They exist so a deployment step can run the *same* code the application runs —
the bucket initializer below uses the application's own storage configuration
and client, rather than a second implementation of the same rules.
"""
