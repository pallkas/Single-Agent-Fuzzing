$_ = "abc123def456";
s/(\d{3})/[$1]/g;
print "$_\n";
