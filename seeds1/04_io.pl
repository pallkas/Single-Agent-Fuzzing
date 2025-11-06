open my $fh, '>', 'tmp_out.txt' or die $!;
print $fh "data\n" x 100;
close $fh;
