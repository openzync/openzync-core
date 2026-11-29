Fix concurrent duplicate session creation surfacing 500: the unique-constraint IntegrityError race is now caught and returned as 409 conflict.
