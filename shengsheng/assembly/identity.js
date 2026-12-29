const identity = view_file("data/identity.md");
return identity ? [{role: "system", content: identity}] : [];
