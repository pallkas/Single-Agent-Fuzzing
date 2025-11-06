my $code = 'sub x { my $s = shift; return $s x 2 }';
eval $code;
print "OK\n" if defined &x;
