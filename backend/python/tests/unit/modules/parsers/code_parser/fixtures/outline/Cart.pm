package Shop::Cart;
use strict;
use warnings;
use List::Util qw(sum);
use Shop::Item;

our $VERSION = '1.0';

# Makes an empty cart.
sub new {
    my ($class, %args) = @_;
    return bless { items => [], owner => $args{owner} }, $class;
}

sub add {
    my ($self, $item) = @_;
    push @{ $self->{items} }, $item;
    return $self;
}

sub total {
    my ($self) = @_;
    return sum(0, map { $_->price } @{ $self->{items} });
}

sub count { scalar @{ $_[0]{items} } }

sub _validate {
    my ($self) = @_;
    die "no owner" unless $self->{owner};
}

package Shop::Item;

sub new {
    my ($class, $price) = @_;
    return bless { price => $price }, $class;
}

sub price { $_[0]{price} }

1;
